# -*- coding: utf-8 -*-
"""log_retention.py —— 按天清理问答日志，保留最近 N 天。

用途：logs/YYYYMMDD/ 每天一个目录（一题一文件），logs/rag-YYYYMMDD.log 是桥接日志。
      「只增不减」的目录迟早吃掉轻量机的 40 GB 盘，这里按天裁掉老日期。

保护规则（宁可多留，不许误删）：
    - 该天目录里只要有一个文件含 `| WARNING` 或 `| ERROR` 或 `Traceback`，整天保留；
    - 今天与未来日期的目录不动；
    - 目录里有非 .log 文件（有人手动放的东西）时，整天保留并报出来。

保留天数：默认读 config.json → ops.log_keep_days（兜底 30），改配置即生效；
         --days 显式传参时以参数为准（临时排查用）。

用法：
    python3 log_retention.py --root /opt/qicheng/qicheng-consult/logs
    python3 log_retention.py --root ./logs --dry              # 只打印计划
    python3 log_retention.py --days 7 --root ./logs --dry     # 临时改口径看看会删什么

输出一行摘要：保留=X 天 删除=Y 天 保护=Z 天（--dry 时删除只计数不落地）。
"""
import argparse
import json
import os
import re
import shutil
import sys
from datetime import date, datetime, timedelta

DAY_DIR = re.compile(r"^(\d{8})$")
RAG_LOG = re.compile(r"^rag-(\d{8})\.log$")
BAD_MARK = ("| WARNING", "| ERROR", "Traceback (most recent call last)")


def _day_of(m):
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def _file_has_warning(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as fp:
            for line in fp:
                for mark in BAD_MARK:
                    if mark in line:
                        return True
    except OSError:
        # 读不了的文件当成有问题：宁可多留一天
        return True
    return False


def _scan_day_dir(path):
    """返回 (有无告警, 非日志杂项列表)。"""
    dirty = False
    junk = []
    for name in sorted(os.listdir(path)):
        fp = os.path.join(path, name)
        if not os.path.isfile(fp) or not name.endswith(".log"):
            junk.append(name)
            continue
        if _file_has_warning(fp):
            dirty = True
    return dirty, junk


def plan(root, days, today=None):
    """算出清理计划，不落地。返回 (keep, delete, protect, err)。"""
    today = today or date.today()
    cutoff = today - timedelta(days=int(days))
    keep, delete, protect = [], [], []
    if not os.path.isdir(root):
        return keep, delete, protect, "日志目录不存在：%s" % root
    for name in sorted(os.listdir(root)):
        fp = os.path.join(root, name)
        if os.path.isdir(fp):
            m = DAY_DIR.match(name)
        else:
            m = RAG_LOG.match(name)
        if not m:
            continue
        d = _day_of(m)
        if d is None or d >= cutoff:
            # 未过期（含今天与未来）一律保留
            keep.append(name)
            continue
        if os.path.isdir(fp):
            dirty, junk = _scan_day_dir(fp)
            if dirty or junk:
                protect.append(name)
                continue
        elif _file_has_warning(fp):
            protect.append(name)
            continue
        delete.append(name)
    return keep, delete, protect, ""


def run(root, days, dry=False, today=None):
    keep, delete, protect, err = plan(root, days, today=today)
    if err:
        print(err)
        return 0, keep, delete, protect
    failed = []
    for name in delete:
        fp = os.path.join(root, name)
        if dry:
            continue
        try:
            if os.path.isdir(fp):
                shutil.rmtree(fp)
            else:
                os.remove(fp)
        except OSError as exc:
            print("删除失败：%s（%s）" % (name, exc), file=sys.stderr)
            failed.append(name)
    delete = [n for n in delete if n not in failed]
    if protect:
        print("因含警告/杂项而保留：%s" % "、".join(protect))
    print("保留=%d 天 删除=%d 天 保护=%d 天%s" % (len(keep), len(delete), len(protect),
                                              "（dry-run）" if dry else ""))
    return 0, keep, delete, protect


def config_days(root):
    """默认保留天数取 config.json → ops.log_keep_days；读不到/不合法就用 30。"""
    try:
        with open(os.path.join(root, "config.json"), encoding="utf-8-sig") as fp:
            val = int(((json.load(fp).get("ops") or {}).get("log_keep_days")))
        return val if val >= 1 else 30
    except Exception:
        return 30


def main(argv=None):
    ap = argparse.ArgumentParser(description="按天清理问答日志")
    ap.add_argument("--days", type=int, default=None,
                    help="保留最近多少天（默认读 config.json → ops.log_keep_days，兜底 30）")
    ap.add_argument("--root", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                   "..", "logs"), help="logs 目录")
    ap.add_argument("--dry", action="store_true", help="只打印计划，不删除")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    days = args.days if args.days is not None else config_days(os.path.dirname(root))
    if days < 1:
        print("--days 必须 ≥ 1", file=sys.stderr)
        return 2
    if args.days is None:
        print("保留天数取自 config.json → ops.log_keep_days = %d" % days)
    run(root, days, dry=args.dry)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())