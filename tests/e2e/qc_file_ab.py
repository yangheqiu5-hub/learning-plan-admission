# -*- coding: utf-8 -*-
"""文件级检索 A/B：v9（8779）对 文件清单+文件挑选（8780），逐题比召回与延迟。

用法：
    python qc_file_ab.py                 # 跑 docs/eval/file_gold.json 的 22 题，写 test_results/
    python qc_file_ab.py --dry           # 只打印题数与 A/B 地址
    python qc_file_ab.py --only 北京      # 只跑问题里含关键字的题
    python qc_file_ab.py --out test_results/xxx.md

前置（三个服务都要在跑，且实验期间不要入库/改索引）：
    8779  v9 应用（A 臂，rag.category_recall / rag.pick 开）
    8780  实验 worktree 应用（B 臂，rag.file_select.enabled=true）
    7871  共享桥接（A 臂候选池口径：agent + 分类召回配额）

口径：
  A 臂 = /api/rag/test（rag_search 全链：覆盖判定 + 挑证 + 每文件限段）；
  A 候选池 = 桥接直调，看「真文件在宽召回+配额池里有没有」；
  B 臂 = 8780 的 /api/rag/test，coverage.file_select 给出文件短名单与回退标记；
  命中 = 期望子串出现在文件名里（任一命中即算），与 qc_rank_diag.py 一致。
硬门（全部满足才算 B 臂可用）：
  B_file_recall ≥ 20/22；B_final_recall ≥ A_final_recall-1；B_top1/top3 ≥ A-1；
  B 中位耗时 ≤ A 中位耗时 + 2.0s；B 文件短名单回退 ≤ 2/22。
"""
import argparse
import datetime
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GOLD = os.path.join(ROOT, "docs", "eval", "file_gold.json")
DEFAULT_V9 = "http://127.0.0.1:8779"
DEFAULT_SPEC = "http://127.0.0.1:8780"
DEFAULT_BRIDGE = "http://127.0.0.1:7871/search"
CATEGORY_AGENTS = ("admission", "career")
QUOTAS = {"C": 24, "P": 12, "D": 12, "I": 8}
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


RETRY = {"n": 0}


def post(url, body, timeout=300, tries=3):
    """POST JSON -> (dict, 耗时)。5xx 视为瞬时故障重试（桥接并发建管线会偶发 500）。

    重试次数记进 RETRY，报告里要写出来：偶发 500 本身是实验要暴露的问题之一，
    但把它当测量噪声吞掉、不记账，就会让「A/B 全是干净样本」变成假象。
    """
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    for i in range(max(1, tries)):
        try:
            raw = OPENER.open(req, timeout=timeout).read().decode("utf-8", "ignore")
            return json.loads(raw), time.time() - t0
        except urllib.error.HTTPError as exc:
            # 把服务端的错误正文带出来：光有 500 没法定位是桥接还是应用
            detail = exc.read().decode("utf-8", "ignore")[:300]
            if exc.code < 500 or i + 1 >= tries:
                raise RuntimeError("HTTP %d @ %s：%s" % (exc.code, url, detail)) from None
            RETRY["n"] += 1
            print("   ⚠️ HTTP %d，重试 %d/%d：%s" % (exc.code, i + 1, tries - 1, detail[:100]))
            time.sleep(1.5 + i)
        except urllib.error.URLError as exc:
            if i + 1 >= tries:
                raise RuntimeError("连接失败 @ %s：%s" % (url, exc)) from None
            RETRY["n"] += 1
            time.sleep(1.5 + i)


def names_of(items):
    return [str((it or {}).get("file_name") or (it or {}).get("source") or "") for it in items or []]


def hit(expected, names, top=None):
    """期望子串是否出现在文件名里；top 给定时只看前 top 个。"""
    pool = names[:top] if top else names
    return any(exp in n for exp in expected for n in pool)


def app_rag(url, q, agent):
    """应用侧 /api/rag/test -> (evidence 文件名, coverage, 耗时)。"""
    data, cost = post(url + "/api/rag/test", {"query": q, "agent": agent})
    if not data.get("ok"):
        raise RuntimeError("%s /api/rag/test 失败：%s" % (url, data.get("error") or data))
    return names_of(data.get("evidence")), data.get("coverage") or {}, cost


def bridge_pool(url, q, agent):
    """A 臂候选池：桥接直调（agent + 分类召回配额），返回文件名列表。"""
    body = {"query": q, "agent": agent, "top_k": 30, "retrieve_k": 100,
            "quota": True, "per_doc_cap": 3}
    if agent in CATEGORY_AGENTS:
        body["category_recall"] = dict(QUOTAS)
    data, _cost = post(url, body)
    return names_of(data.get("items"))


def load_cases(only=None):
    with open(GOLD, encoding="utf-8") as f:
        decl = json.load(f)
    cases = [c for c in (decl.get("cases") or []) if c.get("q") and c.get("expected")]
    if only:
        cases = [c for c in cases if only in c["q"]]
    return cases


def run_case(case, v9, spec, bridge):
    q, agent, exp = case["q"], case.get("agent") or "", case["expected"]
    row = {"q": q, "agent": agent, "expected": exp}
    a_files, a_cov, a_cost = app_rag(v9, q, agent)
    row.update(a_files=a_files, a_cost=a_cost, a_pick=a_cov.get("pick_mode"),
               a_cov=a_cov.get("status"))
    pool = bridge_pool(bridge, q, agent)
    row["pool_files"] = pool
    b_files, b_cov, b_cost = app_rag(spec, q, agent)
    fs = b_cov.get("file_select") or {}
    row.update(b_files=b_files, b_cost=b_cost, b_pick=b_cov.get("pick_mode"),
               b_cov=b_cov.get("status"),
               b_short=fs.get("files") or [], b_short_n=fs.get("n") or 0,
               b_fs_mode=fs.get("mode") or "-", b_fs_reason=fs.get("reason") or "")
    row["a_pool_hit"] = hit(exp, pool)
    row["a_final_hit"] = hit(exp, a_files)
    row["b_file_hit"] = hit(exp, row["b_short"])
    row["b_final_hit"] = hit(exp, b_files)
    row["a_top1"] = hit(exp, a_files, 1)
    row["a_top3"] = hit(exp, a_files, 3)
    row["b_top1"] = hit(exp, b_files, 1)
    row["b_top3"] = hit(exp, b_files, 3)
    return row


def summarize(rows):
    n = len(rows) or 1
    a_costs = [r["a_cost"] for r in rows]
    b_costs = [r["b_cost"] for r in rows]
    s = {
        "n": len(rows),
        "a_pool": sum(1 for r in rows if r["a_pool_hit"]),
        "a_final": sum(1 for r in rows if r["a_final_hit"]),
        "b_file": sum(1 for r in rows if r["b_file_hit"]),
        "b_final": sum(1 for r in rows if r["b_final_hit"]),
        "a_top1": sum(1 for r in rows if r["a_top1"]),
        "a_top3": sum(1 for r in rows if r["a_top3"]),
        "b_top1": sum(1 for r in rows if r["b_top1"]),
        "b_top3": sum(1 for r in rows if r["b_top3"]),
        "b_fallback": sum(1 for r in rows if r["b_fs_mode"] == "fallback"),
        "a_med": statistics.median(a_costs) if a_costs else 0.0,
        "b_med": statistics.median(b_costs) if b_costs else 0.0,
    }
    s["pct"] = {k: round(100.0 * s[k] / n, 1) for k in
                ("a_pool", "a_final", "b_file", "b_final")}
    return s


def gates(s):
    """硬门逐条判定（返回 [(名称, 通过?, 实测口径)]）。"""
    n = s["n"]
    need_file = min(20, n)
    return [
        ("B 文件短名单召回 ≥ %d/%d" % (need_file, n), s["b_file"] >= need_file,
         "%d/%d (%.1f%%)" % (s["b_file"], n, s["pct"]["b_file"])),
        ("B 最终召回 ≥ A 最终召回-1", s["b_final"] >= s["a_final"] - 1,
         "B=%d vs A=%d" % (s["b_final"], s["a_final"])),
        ("B Top1 ≥ A Top1-1", s["b_top1"] >= s["a_top1"] - 1,
         "B=%d vs A=%d" % (s["b_top1"], s["a_top1"])),
        ("B Top3 ≥ A Top3-1", s["b_top3"] >= s["a_top3"] - 1,
         "B=%d vs A=%d" % (s["b_top3"], s["a_top3"])),
        ("B 中位耗时 ≤ A+2.0s", s["b_med"] <= s["a_med"] + 2.0,
         "B=%.2fs vs A=%.2fs" % (s["b_med"], s["a_med"])),
        ("B 短名单回退 ≤ %d/%d" % (min(2, n), n), s["b_fallback"] <= 2,
         "%d/%d" % (s["b_fallback"], n)),
    ]


def mark(ok):
    return "✅" if ok else "❌"


def write_report(path, rows, s, urls):
    gs = gates(s)
    ok = all(g[1] for g in gs)
    lines = []
    lines.append("# 文件级检索 A/B（F1 文件清单 + F2 文件挑选）\n")
    lines.append("- 时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    lines.append("- A 臂（v9）：%s" % urls["v9"])
    lines.append("- B 臂（文件级）：%s" % urls["spec"])
    lines.append("- A 候选池（桥接直调）：%s" % urls["bridge"])
    lines.append("- 题集：%s（%d 题）\n" % (os.path.relpath(GOLD, ROOT), s["n"]))
    lines.append("## 汇总\n")
    lines.append("| 指标 | A（v9） | B（文件级） |")
    lines.append("|---|---|---|")
    lines.append("| 候选池召回（文件在池里） | %d/%d (%.1f%%) | — |"
                 % (s["a_pool"], s["n"], s["pct"]["a_pool"]))
    lines.append("| **文件短名单召回** | — | %d/%d (%.1f%%) |"
                 % (s["b_file"], s["n"], s["pct"]["b_file"]))
    lines.append("| 最终证据召回 | %d/%d (%.1f%%) | %d/%d (%.1f%%) |"
                 % (s["a_final"], s["n"], s["pct"]["a_final"],
                    s["b_final"], s["n"], s["pct"]["b_final"]))
    lines.append("| Top1 命中 | %d | %d |" % (s["a_top1"], s["b_top1"]))
    lines.append("| Top3 命中 | %d | %d |" % (s["a_top3"], s["b_top3"]))
    lines.append("| 中位耗时 | %.2fs | %.2fs |" % (s["a_med"], s["b_med"]))
    lines.append("| 文件短名单回退 | — | %d |" % s["b_fallback"])
    lines.append("| 5xx 重试次数 | 合计 %d（三处调用，含桥接并发建管线偶发 500） | |" % RETRY["n"])
    lines.append("")
    lines.append("## 硬门\n")
    for name, good, detail in gs:
        lines.append("- %s %s（%s）" % (mark(good), name, detail))
    lines.append("")
    lines.append("**结论：%s**" % ("✅ 全部硬门通过，B 臂可用" if ok else "❌ 未过门，B 臂不启用"))
    lines.append("")
    lines.append("## 逐题\n")
    lines.append("| 题 | 官 | 期望 | A池 | A最终 | B短名单 | B最终 | A T1/T3 | B T1/T3 | A耗时 | B耗时 | B短名单份数/模式 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s/%s | %s/%s | %.2fs | %.2fs | %s/%s |" % (
            r["q"], r["agent"], "、".join(r["expected"]),
            mark(r["a_pool_hit"]), mark(r["a_final_hit"]),
            mark(r["b_file_hit"]), mark(r["b_final_hit"]),
            mark(r["a_top1"]), mark(r["a_top3"]),
            mark(r["b_top1"]), mark(r["b_top3"]),
            r["a_cost"], r["b_cost"], r["b_short_n"], r["b_fs_mode"]))
    lines.append("")
    lines.append("## 说明\n")
    lines.append("- 命中口径：期望文件名子串出现在证据/短名单的文件名里（任一命中即算），与 `qc_rank_diag.py` 一致。")
    lines.append("- 「A 候选池」= 桥接 top_k=30 + retrieve_k=100 + 配额（admission/career 带分类召回配额），"
                 "看真文件有没有进池子；它与最终 8 段的差就是选取环的损失。")
    lines.append("- 「文件短名单召回」= 真文件进了 B 臂的文件短名单（coverage.file_select.files）；进不去就等于 B 臂看不见它。")
    lines.append("- 耗时是应用侧 `/api/rag/test` 的墙钟时间，含检索 + 覆盖判定 + 挑证（两臂同口径）。")
    lines.append("- 覆盖判定里的槽位抽取走模型，同一题多次运行可能 full/partial 抖动；召回口径不受影响。")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return ok


def main(argv=None):
    ap = argparse.ArgumentParser(description="文件级检索 A/B（v9 vs 文件清单+文件挑选）")
    ap.add_argument("--v9-url", default=DEFAULT_V9)
    ap.add_argument("--spec-url", default=DEFAULT_SPEC)
    ap.add_argument("--bridge-url", default=DEFAULT_BRIDGE)
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args(argv)
    cases = load_cases(args.only or None)
    if not cases:
        print("❌ 没有可跑的题（检查 %s 与 --only）" % GOLD)
        return 1
    urls = {"v9": args.v9_url, "spec": args.spec_url, "bridge": args.bridge_url}
    if args.dry:
        print("题数=%d | A=%s | B=%s | 桥接=%s" % (len(cases), urls["v9"], urls["spec"], urls["bridge"]))
        for c in cases:
            print("  - [%s] %s -> %s" % (c["agent"], c["q"], "、".join(c["expected"])))
        return 0
    rows = []
    for i, case in enumerate(cases, 1):
        t0 = time.time()
        try:
            row = run_case(case, urls["v9"], urls["spec"], urls["bridge"])
        except Exception as exc:
            print("❌ [%d/%d] %s | %s: %s" % (i, len(cases), case["q"],
                                              type(exc).__name__, str(exc)[:160]))
            return 1
        rows.append(row)
        print("[%d/%d] %s | A池=%s A最终=%s B短=%s B最终=%s | %.1fs" % (
            i, len(cases), case["q"], mark(row["a_pool_hit"]), mark(row["a_final_hit"]),
            mark(row["b_file_hit"]), mark(row["b_final_hit"]), time.time() - t0))
    s = summarize(rows)
    out = args.out or os.path.join(
        ROOT, "test_results", "file-ab-%s.md" % datetime.datetime.now().strftime("%Y%m%d"))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    ok = write_report(out, rows, s, urls)
    print("\n汇总：A池=%d/%d A最终=%d/%d B短名单=%d/%d B最终=%d/%d | A T1/T3=%d/%d B T1/T3=%d/%d | 中位 A=%.2fs B=%.2fs | 回退=%d"
          % (s["a_pool"], s["n"], s["a_final"], s["n"], s["b_file"], s["n"], s["b_final"], s["n"],
             s["a_top1"], s["a_top3"], s["b_top1"], s["b_top3"], s["a_med"], s["b_med"], s["b_fallback"]))
    for name, good, detail in gates(s):
        print("%s %s（%s）" % (mark(good), name, detail))
    if RETRY["n"]:
        print("⚠️ 5xx 重试 %d 次（桥接偶发，见报告）" % RETRY["n"])
    print("已写入：%s" % out)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
