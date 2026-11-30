# -*- coding: utf-8 -*-
"""hc_probe.py —— 云端健康探针：内存/磁盘/桥接内存/负载/应用健康，越线留痕。

定位：只提醒，不自愈（lan-share SPEC 决策 8、看门狗 04 票）。app 由 systemd
      Restart=always 兜底，探针不重启任何东西。

每轮检查（阈值读 config.json → ops 段，热改即生效）：
    mem_available_mb   /proc/meminfo MemAvailable 低于它 → 告警
    disk_free_pct      logs 所在盘剩余百分比低于它 → 告警
    bridge_rss_mb      桥接进程 RSS 超过它 → 告警（服务器实测 ~1.0 GB / 总 1.9 GB）
    cpu_load_1m        1 分钟系统负载超过它 → 告警
    health             GET 127.0.0.1:<port>/api/health 非 200，或 llm.ready=false → 告警

落点：logs/alerts.log 一行 JSON + journald（logger -t qicheng-probe）；
      ops.webhook_url 非空时再 POST 一条纯文本（5 秒超时，失败只记日志不重试）。
去抖：同一类告警 30 分钟内只发一次（状态存 logs/.probe_state.json）。

用法：
    python3 hc_probe.py                 # 服务器上由 systemd timer 每 5 分钟跑
    python3 hc_probe.py --verbose       # 打印每项读数
    python3 hc_probe.py --test-alarm    # 手工制造一条告警（验证通道可用）
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_NAME = ".probe_state.json"
DEDUP_SECONDS = 30 * 60

DEFAULTS = {
    "mem_available_mb": 200,
    "disk_free_pct": 10,
    "bridge_rss_mb": 1400,
    "cpu_load_1m": 4.0,
    "webhook_url": "",
    "port": 8779,
}


def load_cfg(root=ROOT):
    """只读 ops 段；config.json 缺失或损坏时回落默认值（探针不能因配置问题死掉）。"""
    cfg = {}
    try:
        with open(os.path.join(root, "config.json"), encoding="utf-8-sig") as fp:
            cfg = json.load(fp)
    except Exception:
        cfg = {}
    ops = dict(DEFAULTS)
    ops.update({k: v for k, v in ((cfg.get("ops") or {}).items()) if v is not None})
    if not ops.get("port"):
        ops["port"] = (cfg.get("app") or {}).get("port") or DEFAULTS["port"]
    return ops


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as fp:
            return fp.read()
    except OSError:
        return ""


def mem_available_mb():
    for line in _read("/proc/meminfo").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return None


def disk_free_pct(path):
    try:
        u = shutil.disk_usage(path)
        return round(100.0 * u.free / u.total, 1)
    except OSError:
        return None


def _rss_mb(pid):
    for line in _read("/proc/%s/status" % pid).splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) // 1024
    return None


def bridge_rss_mb():
    """优先用 systemd 主进程 PID（/proc/<pid>/status 比解析 ps 输出稳），无 systemd 时扫 /proc。"""
    if os.path.isdir("/run/systemd/system"):
        try:
            pid = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "qicheng-bridge"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
            if pid.isdigit() and int(pid) > 0:
                return _rss_mb(pid)
        except Exception:
            pass
    best = None
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    for name in names:
        if not name.isdigit():
            continue
        if "rag_bridge.py" in _read("/proc/%s/cmdline" % name):
            rss = _rss_mb(name)
            if rss is not None and (best is None or rss > best):
                best = rss
    return best


def cpu_load_1m():
    """Windows 没有 os.getloadavg（本机调试会走到这里），读不到就跳过，不当作失败。"""
    try:
        return round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        return None


def health_ok(port):
    """只看 health 的公开字段（health 免鉴权）：HTTP 200 且 ok=true 且 llm.ready 不为 false。"""
    url = "http://127.0.0.1:%s/api/health" % port
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 绕系统代理
        with opener.open(url, timeout=8) as r:
            code = r.status
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as exc:
        return False, "health 请求失败：%s" % exc
    if code != 200:
        return False, "health 返回 %d" % code
    if data.get("ok") is not True:
        return False, "health.ok != true"
    if (data.get("llm") or {}).get("ready") is False:
        return False, "llm.ready=false"
    return True, "ok"


def check(cfg, root=ROOT):
    """返回告警列表 [(key, 文案)]。"""
    alarms = []
    mem = mem_available_mb()
    if mem is not None and mem < float(cfg["mem_available_mb"]):
        alarms.append(("mem", "可用内存 %d MB < %s MB" % (mem, cfg["mem_available_mb"])))
    disk = disk_free_pct(root)
    if disk is not None and disk < float(cfg["disk_free_pct"]):
        alarms.append(("disk", "磁盘剩余 %.1f%% < %s%%" % (disk, cfg["disk_free_pct"])))
    rss = bridge_rss_mb()
    if rss is not None and rss > float(cfg["bridge_rss_mb"]):
        alarms.append(("bridge_rss", "桥接 RSS %d MB > %s MB" % (rss, cfg["bridge_rss_mb"])))
    load = cpu_load_1m()
    if load is not None and load > float(cfg["cpu_load_1m"]):
        alarms.append(("load", "1 分钟负载 %.2f > %s" % (load, cfg["cpu_load_1m"])))
    ok, why = health_ok(cfg["port"])
    if not ok:
        alarms.append(("health", why))
    return alarms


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
                fp.write(json.dumps({"ts": line["ts"], "webhook_error": str(exc)}, ensure_ascii=False) + "\n")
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
        print("mem=%s disk=%s bridge_rss=%s load=%s" %
              (mem_available_mb(), disk_free_pct(root), bridge_rss_mb(), cpu_load_1m()))
        print("告警：%s" % ("、".join(t for _, t in alarms) or "无"))
    n = send(alarms, cfg, root)
    if n:
        print("已发送 %d 条告警（同类 30 分钟内去抖）" % n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())