# -*- coding: utf-8 -*-
"""检索模式基线：vector vs hybrid（混合检索修复阶段 4）。

直接打桥接 /search，逐题跑两种模式，统计：
  Top1/Top3 命中（期望文件）、coverage 判定分布、耗时、degraded、FTS 参与度。
不经过 app 的生成链路，避免生成侧抖动干扰检索评估。

用法：
    python qc_rag_mode_eval.py                # 跑默认题集，写 test_results/
    python qc_rag_mode_eval.py --k 30         # 改 top_k
    python qc_rag_mode_eval.py --url http://127.0.0.1:7871/search

题集三类（分析文档《混合检索实施分析.md》第四、六节）：
  1. 文号/术语：稀疏检索的主场，hybrid 应当赢；
  2. 软问题：口语化语义查询，hybrid 不应显著劣化；
  3. 易污染：通用词密集的 query，看 FTS 噪音是否把结果带偏。
expected 填「可接受的期望文件」（子串匹配，可多个）；命中口径是文件名而非 chunk。
"""
import argparse
import datetime
import json
import os
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "http://127.0.0.1:7871/search"

CASES = [
    # ── 文号 / 术语（稀疏主场）──────────────────────────────────────────
    {"q": "国发〔2014〕35号", "agent": "admission",
     "expected": ["01-002_1.2政策源头"]},
    {"q": "校额到校是什么", "agent": "admission",
     "expected": ["07-体制内升学路径"]},
    {"q": "等级考赋分是怎么算的", "agent": "admission",
     "expected": ["05-053_4.1北京官方到底怎么算", "05-051_3.完整21级档位表",
                  "05-052_4.关键算法澄清"]},
    {"q": "2027年北京选科补报是什么时候", "agent": "admission",
     "expected": ["13-192_三、北京独有的例外"]},
    {"q": "强基计划选科有什么要求", "agent": "admission",
     "expected": ["06-080_5.1强基计划", "06-081_5.2在京8所高频咨询高校"]},
    {"q": "北京高考本科志愿怎么设置", "agent": "admission",
     "expected": ["04-040_5.2本科志愿设置"]},
    {"q": "什么是3+3模式", "agent": "admission",
     "expected": ["02-013_1.23+3模式"]},
    # ── 软问题（口语化 / 语义）──────────────────────────────────────────
    {"q": "高中语文 你推荐什么资源可以提升", "agent": "learning",
     "expected": ["01-学科规划-大语文"]},
    {"q": "孩子注意力不集中怎么办", "agent": "learning",
     "expected": ["01-学科规划-大语文", "03-学科规划-数学"]},
    {"q": "数学计算总出错怎么练", "agent": "learning",
     "expected": ["03-学科规划-数学"]},
    {"q": "英语听力怎么提升", "agent": "learning",
     "expected": ["02-学科规划-外语"]},
    # ── 易污染（通用词密集）────────────────────────────────────────────
    {"q": "孩子想学医应该怎么选科", "agent": "career",
     "expected": ["06-102_7.2.2首都医科大学", "06-107_7.3三道闸门叠加",
                  "06-072_1.3三种典型组合的覆盖率断崖"]},
    {"q": "集成电路行业需要什么专业", "agent": "career",
     "expected": ["集成电路-04-对口专业", "集成电路-01-行业概览"]},
]


def search(url, q, agent, mode, top_k, timeout=120):
    body = {"query": q, "agent": agent, "mode": mode, "top_k": top_k}
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.time()
    raw = json.loads(opener.open(req, timeout=timeout).read().decode("utf-8"))
    elapsed = time.time() - t0
    items = raw.get("items") or []
    files = [str(it.get("file_name") or it.get("source") or "") for it in items]
    return {
        "files": files,
        "coverage": (raw.get("coverage") or {}).get("status") or "-",
        "degraded": bool(raw.get("degraded")),
        "elapsed": elapsed,
        "stats": raw.get("stats") or {},
        "count": len(items),
    }


def hit(files, expected, k):
    return any(any(e in f for e in expected) for f in files[:k])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--k", type=int, default=30, help="top_k（桥接封顶 30）")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    rows = []
    for case in CASES:
        rec = {"q": case["q"], "agent": case["agent"]}
        for mode in ("vector", "hybrid"):
            try:
                r = search(args.url, case["q"], case["agent"], mode, args.k)
            except Exception as exc:
                rec[mode] = {"error": "%s: %s" % (type(exc).__name__, exc)}
                continue
            rec[mode] = {
                "top1": hit(r["files"], case["expected"], 1),
                "top3": hit(r["files"], case["expected"], 3),
                "coverage": r["coverage"],
                "degraded": r["degraded"],
                "elapsed": r["elapsed"],
                "count": r["count"],
                "fts_kept": r["stats"].get("fts_kept"),
                "top1_file": r["files"][0] if r["files"] else "",
            }
        rows.append(rec)

    def agg(mode, key):
        vals = [r[mode].get(key) for r in rows if "error" not in r[mode]]
        return sum(1 for v in vals if v), len(vals)

    def avg_elapsed(mode):
        # 出错行没有 elapsed，别按 0 计入分母拉低均值（code review 抓过）
        xs = [r[mode]["elapsed"] for r in rows if "elapsed" in r[mode]]
        return sum(xs) / len(xs) if xs else 0.0

    lines = []
    lines.append("# 检索模式基线：vector vs hybrid")
    lines.append("")
    lines.append("- 时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    lines.append("- 桥接：%s | top_k=%d" % (args.url, args.k))
    lines.append("- 题集：%d 题（文号/术语 7、软问题 4、易污染 2）" % len(rows))
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append("| 指标 | vector | hybrid |")
    lines.append("|---|---|---|")
    for label, key in (("Top1 命中", "top1"), ("Top3 命中", "top3")):
        v, vn = agg("vector", key)
        h, hn = agg("hybrid", key)
        lines.append("| %s | %d/%d | %d/%d |" % (label, v, vn, h, hn))
    v_de = sum(1 for r in rows if r["vector"].get("degraded"))
    h_de = sum(1 for r in rows if r["hybrid"].get("degraded"))
    v_cov = {s: sum(1 for r in rows if r["vector"].get("coverage") == s) for s in ("full", "partial", "none", "degraded")}
    h_cov = {s: sum(1 for r in rows if r["hybrid"].get("coverage") == s) for s in ("full", "partial", "none", "degraded")}
    lines.append("| degraded 次数 | %d | %d |" % (v_de, h_de))
    lines.append("| coverage full | %d | %d |" % (v_cov["full"], h_cov["full"]))
    lines.append("| coverage partial | %d | %d |" % (v_cov["partial"], h_cov["partial"]))
    lines.append("| coverage none | %d | %d |" % (v_cov["none"], h_cov["none"]))
    v_ms, h_ms = avg_elapsed("vector"), avg_elapsed("hybrid")
    lines.append("| 平均耗时 | %.2fs | %.2fs |" % (v_ms, h_ms))
    lines.append("")
    lines.append("## 逐题")
    lines.append("")
    lines.append("| 题 | 官 | vector Top1/Top3 | hybrid Top1/Top3 | hybrid 覆盖 | hybrid 耗时 |")
    lines.append("|---|---|---|---|---|---|")
    for r in rows:
        def fmt(m):
            d = r[m]
            if "error" in d:
                return "ERR"
            return "%s / %s" % ("✓" if d["top1"] else "✗", "✓" if d["top3"] else "✗")
        h = r["hybrid"]
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            r["q"], r["agent"], fmt("vector"), fmt("hybrid"),
            h.get("coverage", "-"), ("%.2fs" % h["elapsed"]) if "elapsed" in h else "ERR"))
    lines.append("")
    lines.append("## 说明")
    lines.append("")
    lines.append("- 命中口径：期望文件名出现在 Top1 / Top3 的 `file_name` 里即算命中。")
    lines.append("- vector = 纯语义检索；hybrid = 语义 + BM25（2-gram）RRF 融合。")
    lines.append("- `coverage` 是桥接的要素覆盖判定：full=主体+属性都命中，partial=主体命中，none=主体缺失。")
    lines.append("- 本报告是启用决策依据：hybrid 在文号题赢、软问题不劣化才建议开；否则保持 vector。")

    text = "\n".join(lines) + "\n"
    out = args.out or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "test_results",
        "rag-mode-baseline-%s.md" % datetime.datetime.now().strftime("%Y%m%d"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)

    print(text)
    print("已写入：%s" % out)


if __name__ == "__main__":
    main()
