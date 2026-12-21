# -*- coding: utf-8 -*-
"""检索四环诊断：召回环 → 候选池环 → 选取环，逐题定位核心文件死在哪一环。

服务需先启动（桥接 7871 + 应用 8779）。三环全部走 HTTP，不改任何服务状态：
  1. 召回环：桥接 retrieve_k=100、关配额、放开单文件上限，看宽召回前 30 名的原始排序；
  2. 候选池环：桥接按现状参数（配额 30、每文件 3）出候选池，看核心文件是否被挤掉；
  3. 选取环：应用 /api/rag/test 走真实 rag_search 管线（coverage 过滤 + _pick_diverse），看最终 8 段。

归因口径（对每个期望文件）：
  宽召回未见（>30 名不可见） → 召回问题；
  宽召回可见但池里没有       → 配额问题；
  池里有但最终 8 段没有       → 选取问题。

用法：
    python qc_rank_diag.py            # 跑 18 题写 test_results/
    python qc_rank_diag.py --only 北京  # 只跑标题含关键字的题
"""
import argparse
import datetime
import json
import os
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BRIDGE = "http://127.0.0.1:7871/search"
APP = "http://127.0.0.1:8779"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 现有 13 题（与 qc_rag_mode_eval.py 同源）+ 5 道诊断题。
# expected 是「可接受的期望文件」子串列表，命中口径是文件名而非 chunk。
CASES = [
    # ── 现有 13 题 ────────────────────────────────────────────────
    {"q": "国发〔2014〕35号", "agent": "admission", "expected": ["01-002"]},
    {"q": "校额到校是什么", "agent": "admission", "expected": ["07-体制内升学路径"]},
    {"q": "等级考赋分是怎么算的", "agent": "admission",
     "expected": ["05-053", "05-051", "05-052"]},
    {"q": "2027年北京选科补报是什么时候", "agent": "admission", "expected": ["13-192"]},
    {"q": "强基计划选科有什么要求", "agent": "admission", "expected": ["06-080", "06-081"]},
    {"q": "北京高考本科志愿怎么设置", "agent": "admission", "expected": ["04-040"]},
    {"q": "什么是3+3模式", "agent": "admission", "expected": ["02-013"]},
    {"q": "高中语文 你推荐什么资源可以提升", "agent": "learning", "expected": ["01-学科规划-大语文"]},
    {"q": "孩子注意力不集中怎么办", "agent": "learning",
     "expected": ["01-学科规划-大语文", "03-学科规划-数学"]},
    {"q": "数学计算总出错怎么练", "agent": "learning", "expected": ["03-学科规划-数学"]},
    {"q": "英语听力怎么提升", "agent": "learning", "expected": ["02-学科规划-外语"]},
    {"q": "孩子想学医应该怎么选科", "agent": "career",
     "expected": ["06-102", "06-107", "06-072"]},
    {"q": "集成电路行业需要什么专业", "agent": "career",
     "expected": ["集成电路-04", "集成电路-01"]},
    # ── 5 道诊断题 ────────────────────────────────────────────────
    {"q": "北京新高考选科政策有哪些要求", "agent": "admission",
     "expected": ["04-029", "04-030"]},
    {"q": "北京等级考赋分举个例子", "agent": "admission",
     "expected": ["05-051", "05-052", "05-053"]},
    {"q": "学医的话高中应该怎么选科", "agent": "career",
     "expected": ["06-102", "06-107"]},
    {"q": "程序员平时都干什么工作", "agent": "career",
     "expected": ["大典-4-04", "集成电路-04"]},
    {"q": "孩子写作业注意力不集中怎么回事", "agent": "learning",
     "expected": ["01-学科规划-大语文", "03-学科规划-数学"]},
]


def post(url, body, timeout=180):
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    return json.loads(OPENER.open(req, timeout=timeout).read().decode("utf-8"))


def ring_wide(case):
    """召回环：关配额、放开单文件上限，看宽召回的原始排序（前 30 可见）。"""
    body = {"query": case["q"], "agent": case["agent"], "top_k": 30,
            "retrieve_k": 100, "quota": False, "per_doc_cap": 999}
    t0 = time.time()
    raw = post(BRIDGE, body)
    items = raw.get("items") or []
    files = [str(it.get("file_name") or it.get("source") or "") for it in items]
    return files, raw.get("coverage") or {}, time.time() - t0


def ring_pool(case):
    """候选池环：现状参数（配额 30、每文件 3）。"""
    body = {"query": case["q"], "agent": case["agent"], "top_k": 30,
            "retrieve_k": 100, "quota": True, "per_doc_cap": 3}
    t0 = time.time()
    raw = post(BRIDGE, body)
    items = raw.get("items") or []
    files = [str(it.get("file_name") or it.get("source") or "") for it in items]
    return files, raw.get("coverage") or {}, time.time() - t0


def ring_final(case):
    """选取环：应用真实管线（coverage 过滤 + _pick_diverse → 最终 8 段）。"""
    t0 = time.time()
    raw = post(APP + "/api/rag/test", {"query": case["q"], "agent": case["agent"]})
    ev = raw.get("evidence") or []
    files = [str(it.get("file_name") or it.get("source") or "") for it in ev]
    return files, raw.get("coverage") or {}, raw.get("source") or "", time.time() - t0


def rank_of(files, expected):
    """期望文件在文件列表里的最小名次（1 起）；不在返回 None。"""
    best = None
    for i, f in enumerate(files, start=1):
        if any(e in f for e in expected):
            best = i if best is None else min(best, i)
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="只跑问题含该关键字的题")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    cases = [c for c in CASES if not args.only or args.only in c["q"]]

    rows = []
    for i, case in enumerate(cases, start=1):
        rec = {"q": case["q"], "agent": case["agent"], "n_exp": len(case["expected"])}
        try:
            wide, cov_w, t_w = ring_wide(case)
            rec["wide_rank"] = rank_of(wide, case["expected"])
            rec["wide_n"] = len(wide)
            rec["t_wide"] = t_w
        except Exception as exc:
            rec["wide_err"] = "%s: %s" % (type(exc).__name__, exc)
        try:
            pool, cov_p, t_p = ring_pool(case)
            rec["pool_rank"] = rank_of(pool, case["expected"])
            rec["pool_n"] = len(pool)
        except Exception as exc:
            rec["pool_err"] = "%s: %s" % (type(exc).__name__, exc)
        try:
            fin, cov_f, src, t_f = ring_final(case)
            rec["final_rank"] = rank_of(fin, case["expected"])
            rec["final_n"] = len(fin)
            rec["final_files"] = fin
            rec["coverage"] = (cov_f or {}).get("status") or "-"
            rec["source"] = src
        except Exception as exc:
            rec["final_err"] = "%s: %s" % (type(exc).__name__, exc)
        # 归因：期望文件死于哪一环（任一期望进最终 8 段就算命中）
        if rec.get("final_rank"):
            rec["verdict"] = "命中"
        elif rec.get("pool_rank"):
            rec["verdict"] = "选取丢"
        elif rec.get("wide_rank"):
            rec["verdict"] = "配额丢"
        else:
            rec["verdict"] = "召回丢"
        rows.append(rec)
        print("[%d/%d] %s -> %s" % (i, len(cases), case["q"], rec["verdict"]))

    # ── 汇总 ──
    def cnt(key):
        return sum(1 for r in rows if r.get("verdict") == key)
    lines = []
    lines.append("# 检索四环诊断（A 组基线）")
    lines.append("")
    lines.append("- 时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    lines.append("- 题集：%d 题（现有 13 + 诊断 5，含 2 题重叠）" % len(rows))
    lines.append("")
    lines.append("## 归因汇总")
    lines.append("")
    lines.append("| 归因 | 题数 |")
    lines.append("|---|---|")
    for k in ("命中", "选取丢", "配额丢", "召回丢"):
        lines.append("| %s | %d |" % (k, cnt(k)))
    miss = [r for r in rows if r["verdict"] != "命中"]
    n_top1 = sum(1 for r in rows if r.get("final_rank") == 1)
    n_top3 = sum(1 for r in rows if r.get("final_rank") and r["final_rank"] <= 3)
    lines.append("")
    lines.append("- 最终 8 段含期望文件：%d/%d" % (len(rows) - len(miss), len(rows)))
    lines.append("- Top1：%d/%d | Top3：%d/%d" % (n_top1, len(rows), n_top3, len(rows)))
    lines.append("")
    lines.append("## 归因矩阵（未命中题）")
    lines.append("")
    lines.append("| 题 | 官 | 宽召回名次 | 池名次 | 最终名次 | 归因 | coverage |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in miss:
        lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            r["q"], r["agent"],
            r.get("wide_rank") or ">30/未见", r.get("pool_rank") or "-",
            r.get("final_rank") or "-", r["verdict"], r.get("coverage") or "-"))
    lines.append("")
    lines.append("## 逐题明细")
    lines.append("")
    lines.append("| 题 | 官 | 宽前30 | 池 | 最终8段 | 最终8段含期望 | coverage | 耗时(选) |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in rows:
        ff = "；".join(f[:24] for f in (r.get("final_files") or []))
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["q"], r["agent"],
            r.get("wide_rank") or "-", r.get("pool_rank") or "-",
            r.get("final_rank") or "-",
            ("✓[%d]" % r["final_rank"]) if r.get("final_rank") else "✗",
            r.get("coverage") or "-",
            ("%.1fs" % r["t_final"]) if r.get("t_final") else "ERR"))
        if r["verdict"] != "命中":
            lines.append("| ↳ 8段构成 | | | | %s | | | |" % (ff or "空"))
    lines.append("")
    lines.append("## 说明")
    lines.append("")
    lines.append("- 宽召回环只能看到前 30 名（桥接 total_cap 上限 30），「>30/未见」表示期望文件在宽召回前 30 之外或未召回。")
    lines.append("- 命中口径：任一期望文件子串匹配进对应环的 file_name。")
    lines.append("- 归因顺序：最终 8 段有 → 命中；池有最终没有 → 选取丢；宽召回有池没有 → 配额丢；宽召回没有 → 召回丢。")

    text = "\n".join(lines) + "\n"
    out = args.out or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "test_results",
        "rank-diag-baseline-%s.md" % datetime.datetime.now().strftime("%Y%m%d"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
    print("已写入：%s" % out)


if __name__ == "__main__":
    main()
