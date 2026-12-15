# -*- coding: utf-8 -*-
"""管理台 A 块离线自检：跨天搜索 + CSV 导出（qc_admin_search.py）。

用法：python qc_admin_search.py
覆盖：日期区间排序、账号（姓名/手机号）过滤、关键词过滤、limit 截断、
坏文件跳过、CSV 表头/公式注入转义、_safe_log_path 越界拒绝。
不依赖服务器、网络与真实日志（自建临时目录）。
"""
import os
import shutil
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from core import adminview

FAIL = []


def check(name, cond, detail=""):
    if cond:
        print("✅ " + name)
    else:
        FAIL.append(name)
        print("❌ " + name + (("  → " + str(detail)) if detail else ""))


def log_text(qid, question, account=None, warn=False, answer=None):
    lines = [
        "# 成长罗盘日志 · 2026-11-30 12:00:00",
        "# 问题：" + question,
        "#------------------------------------------------------------",
        "12:00:00 | INFO  | [%s] ─────── 新问题：%s" % (qid, question),
    ]
    if account:
        lines.append("12:00:00 | INFO  | [%s] 账号：%s" % (qid, account))
    lines.append("12:00:00 | INFO  | [%s] R-01 路由 → 升学政策官 | 方式=rule | 0.00s" % qid)
    lines.append("12:00:05 | INFO  | [%s] E-04 检索 | 来源=rag | 命中=9 段 | 耗时=2.1s" % qid)
    if warn:
        lines.append("12:00:06 | WARNING | [%s] [rag] 挑证降级测试行" % qid)
    lines.append("12:00:06 | INFO  | [%s] C-02 问诊轮完成 | 首字=1.2s | 耗时=6.5s | 输出=321字 | 收口=是" % qid)
    if answer:
        import json as _json
        lines.append("12:00:06 | INFO  | [%s] C-04 回答全文｜%s" % (qid, _json.dumps(answer, ensure_ascii=False)))
    return "\n".join(lines) + "\n"


def write(d, name, text):
    path = os.path.join(d, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def main():
    tmp = tempfile.mkdtemp(prefix="qc-admin-")
    old_dir = adminview.LOGS_DIR
    adminview.LOGS_DIR = tmp
    try:
        d29 = os.path.join(tmp, "20261129")
        d30 = os.path.join(tmp, "20261130")
        os.makedirs(d29)
        os.makedirs(d30)
        write(d29, "090000-q1a2b3-浙江选科.log",
              log_text("q1a2b3", "浙江选科物理化学生物可以吗？", "张三（13800001111）", answer="可以先说结论"))
        write(d29, "091500-q2b3c4-艺考路径.log",
              log_text("q2b3c4", "孩子想走艺考路径怎么规划？"))
        write(d30, "120000-q5e6f7-强基计划.log",
              log_text("q5e6f7", "强基计划需要什么条件？", "李四（13900002222）", warn=True))
        write(d30, "_bridge-selfcheck.log", "bridge ok\n")
        write(d30, "130000-badfile-坏文件.log", "not a question log\n")

        # 1. 跨天区间，时间倒序，坏文件/下划线文件跳过
        r = adminview.search_questions("20261129", "20261130")
        check("跨天返回 3 条", len(r["items"]) == 3, r["items"])
        check("按天/时间倒序（12:00 在前）",
              [x["file"][:6] for x in r["items"]] == ["120000", "091500", "090000"], r["items"])
        check("每项带 day 字段", all(x.get("day") in ("20261129", "20261130") for x in r["items"]))
        check("列表不带回答全文", all(not x.get("text") for x in r["items"]))

        # 2. 账号过滤：手机号与姓名
        r = adminview.search_questions("20261129", "20261130", account="13800001111")
        check("手机号过滤 1 条", len(r["items"]) == 1 and r["items"][0]["qid"] == "q1a2b3", r["items"])
        r = adminview.search_questions("20261129", "20261130", account="张三")
        check("姓名过滤 1 条", len(r["items"]) == 1 and r["items"][0]["qid"] == "q1a2b3", r["items"])
        r = adminview.search_questions("20261129", "20261130", account="不存在的人")
        check("无匹配账号 → 空", r["items"] == [] and r["truncated"] is False, r)

        # 3. 关键词
        r = adminview.search_questions("20261129", "20261130", q="强基")
        check("关键词过滤 1 条", len(r["items"]) == 1 and r["items"][0]["qid"] == "q5e6f7", r["items"])
        r = adminview.search_questions("20261129", "20261130", q="q2b3c4")
        check("qid 可作为关键词", len(r["items"]) == 1 and r["items"][0]["qid"] == "q2b3c4", r["items"])

        # 4. limit 截断
        r = adminview.search_questions("20261129", "20261130", limit=1)
        check("limit=1 只返回 1 条", len(r["items"]) == 1, r)
        check("limit=1 置 truncated", r["truncated"] is True, r)

        # 5. 区间无日志 → 空且不炸
        r = adminview.search_questions("20270101", "20270131")
        check("空区间返回空列表", r["items"] == [] and r["truncated"] is False, r)

        # 6. 非法日期回落今天、from>to 交换
        r = adminview.search_questions("bad", "worse")
        check("非法日期回落今天", r["from"] == r["to"] == adminview.today(), r)
        r = adminview.search_questions("20261130", "20261129")
        check("from>to 自动交换", r["from"] == "20261129" and r["to"] == "20261130", r)

        # 7. CSV 表头与转义
        items = [{
            "day": "20261130", "time": "12:00:06", "account": "李四（13900002222）",
            "account_phone": "13900002222", "qid": "q5e6f7",
            "question": "=1+1 强基, 计划", "agent": "升学政策官", "chars": 321,
            "elapsed": 6.5, "evidence": 9, "closed": "是", "warnings": 1,
            "file": "120000-q5e6f7-强基计划.log",
        }]
        csv_text = adminview.search_csv(items)
        first = csv_text.split("\r\n")[0]
        check("CSV 表头 13 列", first == ",".join(adminview._CSV_COLUMNS), first)
        check("CSV 行含日期与账号", "20261130" in csv_text and "13900002222" in csv_text)
        check("公式前缀被转义", "'=1+1" in csv_text, csv_text[-200:])
        check("含逗号字段被引号包裹", '"\'=1+1 强基, 计划"' in csv_text, csv_text[-300:])

        # 8. 越界路径拒绝
        check("_safe_log_path 拒绝 ..", adminview._safe_log_path("..", "x.log") is None)
        check("_safe_log_path 拒绝非 8 位日期", adminview._safe_log_path("2026", "x.log") is None)
        check("_safe_log_path 正常路径可读", adminview._safe_log_path("20261129", "090000-q1a2b3-浙江选科.log") is not None)

        # 9. parse_one 有/无全文
        one = adminview.parse_one("20261129", "090000-q1a2b3-浙江选科.log")
        check("parse_one 默认解析全文", one and one.get("text") == "可以先说结论", one)
        one2 = adminview.parse_one("20261129", "090000-q1a2b3-浙江选科.log", with_text=False)
        check("parse_one(with_text=False) 不解析全文", one2 and one2.get("text") is None, one2)
    finally:
        adminview.LOGS_DIR = old_dir
        shutil.rmtree(tmp, ignore_errors=True)

    print("")
    if FAIL:
        print("❌ %d 项未通过：%s" % (len(FAIL), "；".join(FAIL)))
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
