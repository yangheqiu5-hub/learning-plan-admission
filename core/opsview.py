# -*- coding: utf-8 -*-
"""core/opsview.py —— 云端运维读数：内存 / 磁盘 / 桥接内存 / 负载 / 健康，加告警历史与日志占用。

为什么在 core 而不在 deploy：两处都要用同一套口径。
    - deploy/hc_probe.py：systemd timer 每 5 分钟跑，越线写 logs/alerts.log + journald；
    - server.py 的 /api/admin/ops：管理台「系统体检」卡，不用 ssh 就能看到同样的话。
分开写就会分叉成「日志说内存告警、页面上却是绿的」——这正是 ADR-0041 要堵的洞。

纪律（与 ADR-0037 一致）：只读、只提醒、绝不抛异常、绝不自愈。
    - /proc 读不到（Windows 本机）、getloadavg 不存在 → 对应读数 None，不当失败；
    - 阈值读 config.json → ops 段，热改即生效；缺键回落 DEFAULTS；
    - 判定拆成纯函数 evaluate(readings, thresholds)，qc_ops_check.py 直接喂假读数，
      不去碰真的 /proc 与磁盘。
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import date, datetime

DAY_DIR = re.compile(r"^(\d{8})$")

DEFAULTS = {
    "log_keep_days": 30,
    "mem_available_mb": 200,
    "disk_free_pct": 10,
    "bridge_rss_mb": 1400,
    "cpu_load_1m": 4.0,
    "webhook_url": "",
    "port": 0,          # 0 = 未配，取 app.port，再兜底 PORT_FALLBACK
}

PORT_FALLBACK = 8779

ALERT_LOG = "alerts.log"
BRIDGE_UNIT = "qicheng-bridge"
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 本机探活不该走系统代理


# ---- 基础读数（每个都能单独失败，失败返回 None） ---------------------------

def _text(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as fp:
            return fp.read()
    except OSError:
        return ""


def meminfo(path="/proc/meminfo"):
    """返回 {"total_mb", "available_mb"}；读不到返回 None（Windows 没有这个文件）。"""
    total = avail = None
    for line in _text(path).splitlines():
        if line.startswith("MemTotal:"):
            total = int(line.split()[1]) // 1024
        elif line.startswith("MemAvailable:"):
            avail = int(line.split()[1]) // 1024
    if total is None and avail is None:
        return None
    return {"total_mb": total, "available_mb": avail}


def mem_available_mb(path="/proc/meminfo"):
    info = meminfo(path) or {}
    return info.get("available_mb")


def disk_free_pct(path):
    try:
        u = shutil.disk_usage(path)
        return round(100.0 * u.free / u.total, 1)
    except OSError:
        return None


def rss_mb(pid, proc_dir="/proc"):
    for line in _text(os.path.join(proc_dir, str(pid), "status")).splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) // 1024
    return None


def bridge_rss_mb(proc_dir="/proc", unit=BRIDGE_UNIT):
    """优先问 systemd 主进程 PID（/proc/<pid>/status 比解析 ps 稳），再退回扫 /proc。"""
    if os.path.isdir("/run/systemd/system"):
        try:
            out = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", unit],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
            if out.isdigit() and int(out) > 0:
                return rss_mb(out, proc_dir)
        except Exception:
            pass
    best = None
    try:
        names = os.listdir(proc_dir)
    except OSError:
        return None
    for name in names:
        if not name.isdigit():
            continue
        if "rag_bridge.py" in _text(os.path.join(proc_dir, name, "cmdline")):
            val = rss_mb(name, proc_dir)
            if val is not None and (best is None or val > best):
                best = val
    return best


def cpu_load_1m():
    try:
        return round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        return None


def health_ok(port, timeout=8):
    """只看 health 的公开字段（该接口免鉴权）：HTTP 200 + ok=true + llm.ready 不为 false。"""
    url = "http://127.0.0.1:%s/api/health" % port
    try:
        with _OPENER.open(url, timeout=timeout) as r:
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


# ---- 阈值与判定（纯函数，便于离线测试） ------------------------------------

def thresholds(cfg):
    """config.json 的 ops 段覆盖 DEFAULTS；port 缺省取 app.port。"""
    cfg = cfg or {}
    ops = dict(DEFAULTS)
    for key, val in ((cfg.get("ops") or {}).items()):
        if val is not None:
            ops[key] = val
    if not ops.get("port"):
        ops["port"] = (cfg.get("app") or {}).get("port") or PORT_FALLBACK
    return ops


def readings(cfg, root, th=None):
    """现场读数。root = 仓库根（磁盘按 logs 目录所在盘算）。"""
    th = th or thresholds(cfg)
    mi = meminfo() or {}
    ok, why = health_ok(th["port"])
    return {
        "mem_available_mb": mi.get("available_mb"),
        "mem_total_mb": mi.get("total_mb"),
        "disk_free_pct": disk_free_pct(os.path.join(root, "logs")),
        "bridge_rss_mb": bridge_rss_mb(),
        "load_1m": cpu_load_1m(),
        "health": {"ok": bool(ok), "why": why},
    }


def evaluate(rd, th):
    """读数 → [(key, 文案)]。全部是纯比较，测试直接构造 rd 就能覆盖每条分支。"""
    alarms = []
    mem = rd.get("mem_available_mb")
    if mem is not None and mem < float(th["mem_available_mb"]):
        alarms.append(("mem", "可用内存 %d MB < %s MB" % (mem, th["mem_available_mb"])))
    disk = rd.get("disk_free_pct")
    if disk is not None and disk < float(th["disk_free_pct"]):
        alarms.append(("disk", "磁盘剩余 %.1f%% < %s%%" % (disk, th["disk_free_pct"])))
    rss = rd.get("bridge_rss_mb")
    if rss is not None and rss > float(th["bridge_rss_mb"]):
        alarms.append(("bridge_rss", "桥接 RSS %d MB > %s MB" % (rss, th["bridge_rss_mb"])))
    load = rd.get("load_1m")
    if load is not None and load > float(th["cpu_load_1m"]):
        alarms.append(("load", "1 分钟负载 %.2f > %s" % (load, th["cpu_load_1m"])))
    health = rd.get("health") or {}
    if not health.get("ok"):
        alarms.append(("health", health.get("why") or "health 未通过"))
    return alarms


def check(cfg, root, th=None):
    """一次完整探测：读数 + 告警。hc_probe.py 与 /api/admin/ops 共用。"""
    th = th or thresholds(cfg)
    return evaluate(readings(cfg, root, th), th)


# ---- 告警历史 -------------------------------------------------------------

def read_alerts(root, limit=20):
    """logs/alerts.log 一行一条 JSON；坏行跳过（半截行、手改坏的行不能弄崩管理台）。
    返回新的在前，每条 {"ts", "text", "alarms", "webhook_error"}。"""
    path = os.path.join(root, "logs", ALERT_LOG)
    items = []
    for line in _text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        msgs = [str(x) for x in (obj.get("alarms") or [])]
        items.append({
            "ts": str(obj.get("ts") or ""),
            "text": "；".join(msgs) if msgs else str(obj.get("webhook_error") or ""),
            "alarms": msgs,
            "webhook_error": str(obj.get("webhook_error") or ""),
        })
    # 按时间戳倒序（新的在前）；同秒多条时保持文件里的先后，界面上顺序稳定
    items.sort(key=lambda it: _ts_of(it.get("ts")) or 0, reverse=True)
    return items[:max(0, int(limit))]


def _ts_of(text):
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%S").timestamp()
    except (ValueError, TypeError):
        return None


def recent_alert_count(alerts, now_ts=None, window=86400):
    now_ts = time.time() if now_ts is None else float(now_ts)
    n = 0
    for item in alerts:
        ts = _ts_of(item.get("ts"))
        if ts is not None and 0 <= now_ts - ts <= window:
            n += 1
    return n


# ---- 日志占用 -------------------------------------------------------------

def _dir_bytes(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def log_stats(root, keep_days=30, today=None):
    """logs/ 占用与保留态势：多少个日期目录、多大、最早/最新、超期未清的有哪些。"""
    logs = os.path.join(root, "logs")
    days = []
    total = 0
    try:
        names = sorted(os.listdir(logs))
    except OSError:
        names = []
    for name in names:
        fp = os.path.join(logs, name)
        if os.path.isdir(fp):
            if DAY_DIR.match(name):
                days.append(name)
                total += _dir_bytes(fp)
        elif os.path.isfile(fp):
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    today = today or date.today()
    try:
        keep = int(keep_days)
    except (TypeError, ValueError):
        keep = DEFAULTS["log_keep_days"]
    cutoff = date.fromordinal(today.toordinal() - max(0, keep))
    over = []
    for name in days:
        try:
            d = datetime.strptime(name, "%Y%m%d").date()
        except ValueError:
            continue
        if d < cutoff:
            over.append(name)
    return {
        "days": len(days),
        # 小体量日志（几十 KB）用 MB 显示会一律是 0，所以同时给 KB
        "size_kb": round(total / 1024.0, 1),
        "size_mb": round(total / 1048576.0, 2),
        "oldest": days[0] if days else "",
        "newest": days[-1] if days else "",
        "keep_days": keep,
        "over_keep": over,
    }


# ---- 管理台一屏 -----------------------------------------------------------

def snapshot(cfg, root, limit=20, now_ts=None):
    """管理台「系统体检」卡的数据。status: red（当前有告警）/ yellow（近 24h 有过告警）/ green。"""
    th = thresholds(cfg)
    rd = readings(cfg, root, th)
    alarms = evaluate(rd, th)
    alerts = read_alerts(root, limit=limit)
    recent = recent_alert_count(alerts, now_ts=now_ts)
    if alarms:
        status = "red"
    elif recent:
        status = "yellow"
    else:
        status = "green"
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now_ts) if now_ts else time.localtime()),
        "status": status,
        "readings": rd,
        "thresholds": {k: th[k] for k in ("mem_available_mb", "disk_free_pct", "bridge_rss_mb",
                                         "cpu_load_1m", "log_keep_days")},
        "alarms": [{"key": k, "text": t} for k, t in alarms],
        "alerts": alerts,
        "recent_alerts_24h": recent,
        "logs": log_stats(root, th["log_keep_days"]),
    }
