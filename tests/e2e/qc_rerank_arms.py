# -*- coding: utf-8 -*-
"""跑批对照（v9 §11）：A / A+ / B / C / D 五组 × 18 题，主指标核心文件漏检数。

组定义靠临时改写 config.json 的开关实现（应用每请求热重载配置，不用重启服务）：
    A  = 现状：官范围 + 配额保序（category_recall 关、pick 关）
    A+ = A + 字数放开（intent.length_policy；不影响 /api/rag/test 的检索指标，
         跑它是为了核对检索侧与 A 全等——生成侧字数已在 length-open 报告验过）
    B  = 分类召回 + 规则序（rag.pick.enabled=true + rag.pick.mode=rule）
    C  = 分类召回 + 模型挑证（rag.pick.enabled=true + rag.pick.mode=model，
         并显式 rag.evidence.digest_k=0——本机 config 若开着摘要区，C 组不带）
    D  = C + 摘要区（R3 已落地，rag.evidence.digest_k=8；D/C 的差即摘要区开关）

题集复用 qc_rank_diag.py 的 CASES（18 题=现有 13 + 诊断 5），命中口径同款：
任一期望文件子串匹配进对应环的 file_name。

前置：桥接 7871 与应用 8779 已启动（主控管）。本脚本会临时改写 config.json
（逐组打补丁，跑完按字节原样恢复），实验窗口内不要再发别的应用请求。

用法：
    python qc_rerank_arms.py                    # 全组跑（A/A+/B/C/D）
    python qc_rerank_arms.py --groups A,B,C     # 只跑指定组
    python qc_rerank_arms.py --only 北京        # 只跑问题含关键字的题
    python qc_rerank_arms.py --dry              # 只打印各组补丁，不改配置不发请求
"""
import argparse
import datetime
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 题集/HTTP 工具复用四环诊断版（worktree 版，主仓那份是旧两环版）
from qc_rank_diag import APP, BRIDGE, CASES, post, rank_of

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(ROOT, "config.json")
OUT_DIR = os.path.join(ROOT, "test_results")

# R3 摘要区（ticket 05）已落地：D 组跑批放开 digest_k=8（C 组显式置 0；
# 2026-11-19 实测问诊流提示词预算：20 条顶破 10.5k 硬门，按预算倒推 8 条×30 字）。
# 注意：/api/rag/test 只走检索链路，摘要区只影响提示词侧（prepare→chat），
# D 组的检索指标应与 C 全等——差异验证要靠问诊流实测与 tmp_smoke_05 的渲染断言。
DIGEST_IMPL = True

# 与桥接侧 _category_retrieve 的默认配额一致（v9 §4）：C 选科/P 规划/D 大典/I 集成电路
DEFAULT_QUOTAS = {"C": 24, "P": 12, "D": 12, "I": 8}

# 政策题验收（v9 §14-1）：04-029/04-030 的自然排名要进候选池前 10
POLICY_PROBE = {"04-029": "04-029", "04-030": "04-030"}

GROUPS = [
    ("A", {"rag.category_recall.enabled": False, "rag.pick.enabled": False}),
    ("A+", {"rag.category_recall.enabled": False, "rag.pick.enabled": False,
            "intent.length_policy.enforce": False}),
    ("B", {"rag.category_recall.enabled": True, "rag.pick.enabled": True,
            "rag.pick.mode": "rule"}),
    ("C", {"rag.category_recall.enabled": True, "rag.pick.enabled": True,
            "rag.pick.mode": "model", "rag.evidence.digest_k": 0}),
    ("D", {"rag.category_recall.enabled": True, "rag.pick.enabled": True,
            "rag.pick.mode": "model", "rag.evidence.digest_k": 8,
            "rag.evidence.digest_clip": 30}),
]


def set_path(cfg, dotted, val):
    """按点路径写值（如 rag.pick.mode）；中间层缺了就补 dict。"""
    keys = dotted.split(".")
    cur = cfg
    for k in keys[:-1]:
        cur = cur.setdefault(k, {})
    cur[keys[-1]] = val


def write_config(cfg):
    """config.json 只用 python json.dump(ensure_ascii=False, indent=2) 写（纪律 2）。"""
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def ring_pool_cat(case):
    """候选池环（分类召回口径）：桥接直查，看期望文件在池里的自然名次。

    与应用侧下发同参数（配额/每文件 3 段），用于验收 1 的自然排名口径
    （core_boost 补位命中单独记账，不混入本环——桥接 stats.core_added 另记）。
    """
    body = {"query": case["q"], "agent": case["agent"], "top_k": 30,
            "retrieve_k": 100, "quota": True, "per_doc_cap": 3,
            "category_recall": DEFAULT_QUOTAS}
    t0 = time.time()
    raw = post(BRIDGE, body)
    files = [str(it.get("file_name") or it.get("source") or "") for it in (raw.get("items") or [])]
    return files, raw.get("stats") or {}, time.time() - t0


def run_group(name, cases, want_probe):
    """一组跑批：逐题打 /api/rag/test，走应用真实管线（含挑证）。"""
    rows = []
    for i, case in enumerate(cases, start=1):
        rec = {"q": case["q"], "agent": case["agent"], "expected": case["expected"]}
        try:
            t0 = time.time()
            raw = post(APP + "/api/rag/test",
                       {"query": case["q"], "agent": case["agent"],
                        "qid": "arms-%s-%02d" % (name, i)})
            rec["elapsed"] = round(time.time() - t0, 2)
            ev = raw.get("evidence") or []
            files = [str(it.get("file_name") or it.get("source") or "") for it in ev]
            rec["final_rank"] = rank_of(files, case["expected"])
            rec["final_n"] = len(ev)
            rec["final_files"] = files
            cov = raw.get("coverage") or {}
            rec["coverage"] = cov.get("status") or "-"
            pk = cov.get("pick") or {}
            rec["pick_mode"] = pk.get("mode") or "-"
            rec["pick_reason"] = pk.get("reason") or ""
            rec["spread"] = pk.get("spread") or {}
            ret = cov.get("retrieval") or {}
            rec["cat"] = ret.get("category") or {}
            core_added = set(ret.get("core_added") or [])
            rec["core_hit"] = sum(1 for f in files if f in core_added)
        except Exception as exc:
            rec["err"] = "%s: %s" % (type(exc).__name__, exc)
        # 政策题池内自然名次（只在开了分类召回的组做）
        if want_probe and any(p in case["expected"] for p in POLICY_PROBE):
            try:
                pfiles, pstats, p_t = ring_pool_cat(case)
                rec["probe"] = {p: rank_of(pfiles, [p]) for p in POLICY_PROBE}
                rec["probe_n"] = len(pfiles)
                rec["probe_core"] = pstats.get("core_added") or []
                rec["probe_t"] = round(p_t, 2)
            except Exception as exc:
                rec["probe_err"] = "%s: %s" % (type(exc).__name__, exc)
        rows.append(rec)
        mark = ("✓[%d]" % rec["final_rank"]) if rec.get("final_rank") else "✗"
        extra = (" | pick=%s" % rec["pick_mode"]) if rec.get("pick_mode", "-") != "-" else ""
        print("[%s %2d/%d] %s -> %s%s" % (name, i, len(cases), case["q"], mark, extra))
    return rows


def summarize(name, rows):
    n = len(rows)
    hit = sum(1 for r in rows if r.get("final_rank"))
    top1 = sum(1 for r in rows if r.get("final_rank") == 1)
    top3 = sum(1 for r in rows if r.get("final_rank") and r["final_rank"] <= 3)
    modes = {}
    for r in rows:
        m = r.get("pick_mode") or "-"
        modes[m] = modes.get(m, 0) + 1
    times = sorted(r["elapsed"] for r in rows if r.get("elapsed") is not None)
    med = times[len(times) // 2] if times else 0
    core = sum(r.get("core_hit") or 0 for r in rows)
    return {"group": name, "n": n, "hit": hit, "miss": n - hit,
            "top1": top1, "top3": top3, "modes": modes, "median_s": med, "core_hit": core}


def build_report(summaries, results, cases, skipped):
    lines = []
    lines.append("# 跑批对照 rerank-arms（v9 §11）")
    lines.append("")
    lines.append("- 时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    lines.append("- 题集：%d 题（现有 13 + 诊断 5，复用 qc_rank_diag CASES）" % len(cases))
    lines.append("- 服务：桥接 %s + 应用 %s（主控启动）" % (BRIDGE, APP))
    lines.append("- 组定义：A=现状（官范围+配额保序）| A+=A+字数放开 | B=分类召回+规则序 | "
                 "C=分类召回+模型挑证 | D=C+摘要区")
    if skipped:
        lines.append("- 跳过：%s" % "；".join(skipped))
    lines.append("")
    lines.append("## 汇总（主指标：核心文件漏检数）")
    lines.append("")
    lines.append("| 组 | 漏检 | Top1 | Top3 | pick_mode 分布 | 中位耗时 | 核心补位命中 |")
    lines.append("|---|---|---|---|---|---|---|")
    for s in summaries:
        lines.append("| %s | %d/%d | %d/%d | %d/%d | %s | %.1fs | %d |" % (
            s["group"], s["miss"], s["n"], s["top1"], s["n"], s["top3"], s["n"],
            "、".join("%s×%d" % kv for kv in sorted(s["modes"].items())) or "-",
            s["median_s"], s["core_hit"]))
    lines.append("")
    lines.append("## 逐组明细")
    for name, rows in results:
        lines.append("")
        lines.append("### %s 组" % name)
        lines.append("")
        lines.append("| 题 | 官 | 名次 | coverage | pick_mode | reason | spread | 耗时 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for r in rows:
            if r.get("err"):
                lines.append("| %s | %s | ERR | %s | | | | |" % (r["q"], r["agent"], r["err"]))
                continue
            lines.append("| %s | %s | %s | %s | %s | %s | %s | %.1fs |" % (
                r["q"], r["agent"],
                ("✓[%d]" % r["final_rank"]) if r.get("final_rank") else "✗",
                r.get("coverage") or "-", r.get("pick_mode") or "-",
                r.get("pick_reason") or "-",
                "、".join("%s%d" % kv for kv in sorted((r.get("spread") or {}).items())) or "-",
                r.get("elapsed") or 0))
        probe_rows = [r for r in rows if r.get("probe")]
        if probe_rows:
            lines.append("")
            lines.append("政策题自然排名（04-029/04-030 池内名次，验收 1 口径；"
                         "core_boost 补位单独记账）：")
            lines.append("")
            lines.append("| 题 | 池段数 | 04-029 名次 | 04-030 名次 | 补位文件 |")
            lines.append("|---|---|---|---|---|")
            for r in probe_rows:
                p = r.get("probe") or {}
                lines.append("| %s | %s | %s | %s | %s |" % (
                    r["q"], r.get("probe_n") or "-",
                    p.get("04-029") or ">池外", p.get("04-030") or ">池外",
                    "、".join(r.get("probe_core") or []) or "-"))
    lines.append("")
    lines.append("## 说明")
    lines.append("")
    lines.append("- 命中口径：任一期望文件子串匹配进最终 8 段的 file_name（与 qc_rank_diag 同款）。")
    lines.append("- 漏检 = 18 题里「期望核心文件未进最终 8 段」的题数；C 优于 B = 漏检下降且 Top1/Top3 不劣化、"
                 "C 组 pick_mode=rule（回退）比例 ≤25%。")
    lines.append("- learning/talent 官按 ADR-0023 保持隔离，不带 category_recall（不挑证），"
                 "两道 learning 题在所有组走原管线，漏检口径跨组一致。")
    lines.append("- A+ 的字数开关不进检索链路，检索指标应与 A 全等（这是它的核对意义，不是新组）。")
    lines.append("- 核心补位命中 = 最终 8 段里来自桥接 core_added 补位文件的段数（单独记账，"
                 "不算自然召回，v9 §14-1）。")
    lines.append("- 本脚本跑完会把 config.json 按字节恢复；恢复后如需再跑别的组，直接重跑本脚本。")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--groups", default="", help="只跑指定组（逗号分隔，如 A,B,C；默认全组）")
    ap.add_argument("--only", default="", help="只跑问题含该关键字的题")
    ap.add_argument("--out", default="", help="报告落盘路径（默认 test_results/rerank-arms-<日期>.md）")
    ap.add_argument("--dry", action="store_true", help="只打印各组补丁，不改配置不发请求")
    args = ap.parse_args()
    cases = [c for c in CASES if not args.only or args.only in c["q"]]
    wanted = [g for g in GROUPS if not args.groups or g[0] in
              {x.strip() for x in args.groups.split(",")}]

    if args.dry:
        for name, patch in wanted:
            print("[%s] %s" % (name, patch))
        print("(dry：不改 config.json，不发请求)")
        return

    # config.json 打补丁前整份备份（字节级恢复，避免热重载窗口留下实验开关）
    backup = open(CONFIG_PATH, "rb").read()
    summaries, results, skipped = [], [], []
    try:
        for name, patch in wanted:
            if name == "D" and not DIGEST_IMPL:
                skipped.append("D（DIGEST_IMPL=False——R3 摘要区被手动关闭，查 ticket 05）")
                continue
            cfg = json.loads(backup.decode("utf-8"))
            for dotted, val in patch.items():
                set_path(cfg, dotted, val)
            write_config(cfg)
            print("── %s 组（补丁：%s）" % (name, patch))
            rows = run_group(name, cases, want_probe=patch.get("rag.category_recall.enabled"))
            summaries.append(summarize(name, rows))
            results.append((name, rows))
    finally:
        with open(CONFIG_PATH, "wb") as f:
            f.write(backup)
        print("config.json 已按字节恢复")

    if not summaries:
        print("没有组被跑到（D 被跳过且未指定其他组？用 --groups A,B,C）")
        return
    text = build_report(summaries, results, cases, skipped)
    out = args.out or os.path.join(OUT_DIR, "rerank-arms-%s.md" %
                                   datetime.datetime.now().strftime("%Y%m%d"))
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    print()
    print(text)
    print("已写入：%s" % out)


if __name__ == "__main__":
    main()
