# -*- coding: utf-8 -*-
"""管理台 · 指标看板与反馈清单离线自检（ADR-0039）。

不连服务器、不依赖 LLM：往临时目录造几份假日志，把 adminview.LOGS_DIR 指过去，
断言（1）指标齐全且与 search_csv 同一批题口径一致（题数/警告数/证据分布/最慢题）；
（2）反馈清单 Markdown 每题一节、含问题/全文、无明文口令；
（3）异常输入（坏参数、空目录、越界日期）不抛。

用法：python qc_admin_metrics.py            # 退出码 0=全过，1=有 FAIL
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from core import adminview

FAIL = []


def ok(cond, msg):
    print(("  ✅ " if cond else "  ❌ ") + msg)
    if not cond:
        FAIL.append(msg)


# 注意：线上 qid 形如 qc-20261128-xxxx；_RE_QID 要求 [] 内至少 3 个字符，造数据别用 q1。
def write_log(root, day, fname, qid, question, account, agent, elapsed, evid, closed, warning_codes):
    """造一份格式与线上真实日志一致的假日志。"""
    import json
    d = os.path.join(root, day)
    os.makedirs(d, exist_ok=True)
    rows = ["# 成长罗盘日志 · " + day, "# 问题：" + question,
            "09:00:01 | INFO  | [" + qid + "] ─────── 新问题"]
    if account:
        rows.append("09:00:02 | INFO  | 账号：" + account + "（86138000001）")
    rows.append("09:00:03 | INFO  | R-01 路由 → " + agent)
    for code in warning_codes:
        if code:
            rows.append("09:00:05 | WARNING | [" + code + "] 检索降级")
        else:
            rows.append("09:00:05 | WARNING | [rag] 挑证挑空（不带 trace code）")
    rows.append("09:00:09 | INFO  | 命中=" + str(evid) + " 段")
    rows.append("09:00:20 | INFO  | 收口=" + closed + " · 输出=" + str(len(question) * 3) + "字 · 耗时=" + str(elapsed) + "s")
    rows.append("09:00:21 | INFO  | C-04 回答全文｜" + json.dumps("## 建议\n先看" + question, ensure_ascii=False))
    with open(os.path.join(d, fname), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(rows) + "\n")


def point_at(root):
    """把 adminview 指向假日志目录。

    _files_of 直接拼模块常量 LOGS_DIR（改它是有效的），但 _day_dirs() 自己拼
    LOGS_DIR 取日期目录列表——这里一并替身掉，等价于「服务器上 logs/ 就长这样」。
    """
    adminview.LOGS_DIR = root
    def fake_dirs():
        if not os.path.isdir(root):
            return []
        return sorted((x for x in os.listdir(root)
                       if len(x) == 8 and x.isdigit() and os.path.isdir(os.path.join(root, x))),
                      reverse=True)
    adminview._day_dirs = fake_dirs


def main():
    import shutil
    import tempfile
    root = tempfile.mkdtemp(prefix="qc_admin_metrics_")
    orig_dirs = adminview._day_dirs
    orig_root = adminview.LOGS_DIR
    try:
        write_log(root, "20261128", "090001-aaa-a1.log", "qc-demo-0001", "上海初三怎么选科",
                  "张妈妈", "选科", "3.5", 6, "是", [])
        write_log(root, "20261128", "091500-bbb-b2.log", "qc-demo-0002", "物理学不动",
                  "", "学科", "12.25", 0, "否", ["E-05", "E-05", ""])
        write_log(root, "20261129", "101500-ccc-c3.log", "qc-demo-0003", "职业规划",
                  "李爸爸", "规划", "7", 9, "是", ["W-01"])
        with open(os.path.join(root, "20261129", "rag-20261129.log"), "w", encoding="utf-8") as f:
            f.write("桥接日志不该进问题流")
        point_at(root)

        print("[1] 指标看板")
        m = adminview.metrics("20261128", "20261129")
        t = m["totals"]
        ok(t["questions"] == 3, "题数=3 （实际 %s）" % t["questions"])
        ok(t["accounts"] == 1, "参与账号=1（当前假数据同一手机号）（实际 %s）" % t["accounts"])
        ok(abs((t["avg_elapsed"] or 0) - 7.58) < 0.02, "平均耗时=7.58 （实际 %s）" % t["avg_elapsed"])
        ok(t["median_elapsed"] == 7, "中位耗时=7 （实际 %s）" % t["median_elapsed"])
        ok(t["warnings"] == 4, "警告总数=4（含 1 条未编码）（实际 %s）" % t["warnings"])
        ok(t["zero_evidence"] == 1, "证据 0 段=1 （实际 %s）" % t["zero_evidence"])
        ok(t["no_answer"] == 0, "未记收口=0（假数据三题都有收口标记）（实际 %s）" % t["no_answer"])
        ok([x["agent"] for x in m["by_agent"]] == sorted(["规划", "学科", "选科"]), "按专家分组（题数相同时按名称排序）")
        ok(m["warnings_top"][:1] == [{"code": "E-05", "n": 2}], "错误码 Top1=E-05 x2 （实际 %s）" % m["warnings_top"][:1])
        ok(sum(x["n"] for x in m["warnings_top"]) == t["warnings"], "错误码统计之和 = 警告总数（差额归入（未编码））")
        ok(m["evidence_hist"] == {"0": 1, "1-3": 0, "4-7": 1, "8+": 1}, "证据分布 0/4-7/8+ 各 1")
        ok(m["slowest"][0]["file"] == "091500-bbb-b2.log", "最慢的是 12.25s 那题")
        ok(len(m["slowest"]) == 3, "最慢列表含 3 题")

        print("[2] 与 A 块 CSV 同一批题（口径一致）")
        items = adminview.search_questions("20261128", "20261129")["items"]
        csv_text = adminview.search_csv(items)
        ok(len(items) == t["questions"], "CSV 行数等于指标题数")
        ok(csv_text.count("\r\n") == 4, "CSV 含表头+3 行 （实际 %s）" % csv_text.count("\r\n"))
        ok(sum(int(i["warnings"] or 0) for i in items) == t["warnings"], "CSV 警告列求和 = 指标警告总数")
        ok(sorted(round(i["elapsed"], 2) for i in items) == [3.5, 7.0, 12.25], "CSV 耗时列与假日志一致")

        print("[3] 日期与异常参数")
        ok(adminview.metrics("20261129", "20261129")["totals"]["questions"] == 1, "只看 11-29 时只有 1 题")
        ok(adminview.metrics("20261129", "20261128")["totals"]["questions"] == 3, "日期倒置自动交换")
        sub = adminview.metrics("20261128", "20261129", account="张妈妈")
        ok(sub["totals"]["questions"] == 1, "按账号筛选生效（张妈妈 1 题）")
        bad = adminview.metrics("x", "not-a-day", account="")
        ok(bad["from"] == bad["to"], "坏日期回落到今天且不报错")

        print("[4] 反馈清单 Markdown")
        md = adminview.feedback_markdown("20261128", "20261129")
        ok(md.count("\n## ") == 3, "每题一节（3 节）（实际 %s）" % md.count("\n## "))
        ok("上海初三怎么选科" in md, "含问题原文")
        ok("> 先看上海初三怎么选科" in md, "回答全文以引用块形式出现")
        ok("E-05" in md, "含 trace code")
        ok(adminview.feedback_markdown("20261128", "20261129", limit=1).count("\n## ") == 1, "limit 生效")
        ok("share_pin" not in md, "不含 share_pin 字段")

        print("[5] 空目录不崩")
        empty = tempfile.mkdtemp(prefix="qc_admin_metrics_empty_")
        point_at(empty)
        e = adminview.metrics()
        ok(e["totals"]["questions"] == 0 and e["totals"]["avg_elapsed"] is None, "空目录返回 0 题且无均值")
        ok("共 0 题" in adminview.feedback_markdown(), "空目录反馈清单仍可生成")
        shutil.rmtree(empty, ignore_errors=True)
    finally:
        adminview._day_dirs = orig_dirs
        adminview.LOGS_DIR = orig_root
        shutil.rmtree(root, ignore_errors=True)

    print("")
    if FAIL:
        print("❌ %d 项未过：%s" % (len(FAIL), "; ".join(FAIL)))
        return 1
    print("✅ 全部通过（指标看板 + 反馈清单）")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
