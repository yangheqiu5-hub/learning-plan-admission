# -*- coding: utf-8 -*-
"""录取冲/稳/保分档的跨年回测（ADR-0080/0083，2026-12-15 校准）。

做法：用 **2025** 的投档线 + 一分一段给一批真实分数做「冲/稳/保」展示（直接调
`layers.admission.pick`，与线上同一套去重、贴近度排序、每档 6 条），再看这些院校
专业组在 **2026** 的真实投档位次——「录取命中」= 2026 组位次 ≥ 该生 2026 位次。
锚点分数取 680…480（家长真实问法集中在 500–620）。

口径：位次跨年可比（分数不可比），所以同一分数在两年各自换成位次；2026 位次当
「我的位次」，2025 位次当「上年参考」。展示行命中率才是家长看到的标签可信度，
band-wide 命中率只作参考（贴边组天然更容易被展示）。

用法：python qc_admission_backtest.py
前置：data/admission/beijing/{2025,2026}.json 已生成（纯离线，不需要桥接/模型）。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.stdout.reconfigure(encoding="utf-8")

from layers import admission as A  # noqa: E402

FAIL = []
ANCHORS = (680, 660, 640, 620, 600, 580, 560, 540, 520, 500, 480)
SUBJECTS = ("物理", "化学", "生物")  # 物化生：覆盖物理＋化学的硬要求


def check(name, cond, detail=""):
    print(("  ✅ " if cond else "  ❌ ") + name + (("  ← " + str(detail)) if detail else ""))
    if not cond:
        FAIL.append(name)


def main():
    d25, d26 = A.load("北京", 2025), A.load("北京", 2026)
    check("两年数据都可加载", d25 and d26 and d25["year"] == 2025 and d26["year"] == 2026)
    if not (d25 and d26):
        print("\n未通过 %d 项" % len(FAIL))
        return 1

    idx = {(g["school"], g["group"]): g for g in d26["groups"]}
    matched = sum(1 for g in d25["groups"] if (g["school"], g["group"]) in idx)
    rate = matched / float(len(d25["groups"]))
    print("\n组匹配：2025 %d 组 / 2026 %d 组 / 按「院校+专业组」对上 %d（%.1f%%）"
          % (len(d25["groups"]), len(d26["groups"]), matched, 100 * rate))
    check("跨年组匹配率 ≥ 90%", rate >= 0.90, "%.1f%%" % (100 * rate))

    # 位次漂移：用来判断「今年比去年整体更容易/更难」
    drift = sorted(A.rank_for_score(d26, g["score"]) / float(A.rank_for_score(d25, g["score"]))
                   for g in d25["groups"] if (g["school"], g["group"]) in idx)
    q = lambda p: drift[int(p * (len(drift) - 1))]
    print("本组位次比 2026/2025：p10=%.3f p50=%.3f p90=%.3f"
          % (q(.1), q(.5), q(.9)))
    print("一分一段表底位次：2025=%d / 2026=%d（考生规模 %.1f%%）"
          % (max(r["cum"] for r in d25["score_rank"] if not r.get("gt")),
             max(r["cum"] for r in d26["score_rank"] if not r.get("gt")),
             100 * (max(r["cum"] for r in d26["score_rank"] if not r.get("gt")) /
                    float(max(r["cum"] for r in d25["score_rank"] if not r.get("gt"))) - 1)))

    print("\n展示行命中率（2025 预测 → 2026 结果）：")
    agg = {b: [0, 0] for b in ("冲", "稳", "保")}
    per = {}
    for s in ANCHORS:
        u = A.rank_for_score(d26, s)          # 2026 位次 = 我的位次
        s25 = A.score_for_rank(d25, u)        # 同一「位次」在 2025 的分数
        res = A.pick(d25, s25, SUBJECTS)      # 用 2025 数据出冲/稳/保（线上同一函数）
        got = {b: [0, 0] for b in agg}
        if res:
            for b in agg:
                for row in res["buckets"][b]:
                    other = idx.get((row["school"], row["group"]))
                    if not other:
                        continue
                    got[b][0] += 1
                    got[b][1] += A.rank_for_score(d26, other["score"]) >= u
        per[s] = got
        for b in agg:
            agg[b][0] += got[b][0]
            agg[b][1] += got[b][1]
        print("  %d分 u=%d | 冲 %d/%d(%.0f%%) 稳 %d/%d(%.0f%%) 保 %d/%d(%.0f%%)" % (
            s, u,
            got["冲"][1], got["冲"][0], 100 * got["冲"][1] / got["冲"][0] if got["冲"][0] else 0,
            got["稳"][1], got["稳"][0], 100 * got["稳"][1] / got["稳"][0] if got["稳"][0] else 0,
            got["保"][1], got["保"][0], 100 * got["保"][1] / got["保"][0] if got["保"][0] else 0))
    hit = {b: (h / float(t) if t else 0.0) for b, (t, h) in agg.items()}
    print("  合计：冲 %.0f%%(n=%d) / 稳 %.0f%%(n=%d) / 保 %.0f%%(n=%d)" % (
        100 * hit["冲"], agg["冲"][0], 100 * hit["稳"], agg["稳"][0], 100 * hit["保"], agg["保"][0]))

    print("")
    check("保档（≥1.12，无上界）命中率 ≥ 88%", hit["保"] >= 0.88, "%.0f%%" % (100 * hit["保"]))
    check("稳档（0.98–1.12）命中率 68%–88%", 0.68 <= hit["稳"] <= 0.88, "%.0f%%" % (100 * hit["稳"]))
    check("冲档（0.75–0.98）命中率 50%–80%", 0.50 <= hit["冲"] <= 0.80, "%.0f%%" % (100 * hit["冲"]))
    check("三档都有足量展示行（各 ≥ 40）", all(agg[b][0] >= 40 for b in agg),
          {b: agg[b][0] for b in agg})

    doc = d26
    print("\n分档结构（2026 现势数据，物化生）：")
    # 440 分：投档线表最低 429 分，所有组的位次都还在 1.06–1.12 倍以内 → 保档本来就没有，
    # 必须明说「表内没有更靠后的组」，不能静默少一档。
    for score, want in ((680, {"冲", "稳", "保"}), (620, {"冲", "稳", "保"}), (440, {"冲", "稳"})):
        res = A.pick(doc, score, SUBJECTS)
        have = {b for b in ("冲", "稳", "保") if res and res["buckets"][b]}
        check("%d 分分档 = %s" % (score, "/".join(sorted(want))), have == want, sorted(have))
        md = A.format_pick(res, doc)
        if "保" not in want:
            check("%d 分保档空缺有说明" % score,
                  "「保」档空缺" in md and "投档线表最低 %d 分" % (res.get("table_min") or 0) in md,
                  md[-80:].replace("\n", " "))
    res620 = A.pick(doc, 620, SUBJECTS)
    check("620 分冲档位次都比自己靠前", all(r["rank"] < res620["user_rank"] for r in res620["buckets"]["冲"]))
    check("620 分保档位次都比自己靠后", all(r["rank"] > res620["user_rank"] for r in res620["buckets"]["保"]))
    check("保档不再受 1.35 截断（680 分保档 ratio > 1.35）",
          any(r["ratio"] > 1.35 for r in A.pick(doc, 680, SUBJECTS)["buckets"]["保"]))

    print("")
    if FAIL:
        print("未通过 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
