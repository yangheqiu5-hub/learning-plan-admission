# -*- coding: utf-8 -*-
"""离线评测：7178 条真实家长提问全量跑 detect_intent（纯词根，零 LLM）。
产出评测报告：五类分布 / L4R 变体 / 吗尾兜底 / 漏词 top30 / 错判抽查。"""
import os, re, sys, json, collections

PROJ = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, PROJ)
XLSX = r"D:\项目\261106\doc\整理\家长测评数据整理.xlsx"
OUT_MD = r"D:\项目\261106\doc\整理\评测报告_判定分布_v1.md"
DUMP = r"D:\项目\261106\doc\整理\_corpus_dump.json"  # 供聚类脚本复用（kotaemon venv 无 openpyxl）

import openpyxl
import server

# ---------- 读语料 ----------
wb = openpyxl.load_workbook(XLSX, data_only=True, read_only=True)
ws = wb["问答语料"]
corpus = []
for r in ws.iter_rows(min_row=2, values_only=True):
    if not r or not r[2]:
        continue
    corpus.append({"tag": r[1] or "", "text": str(r[2]).strip(), "n": int(r[3] or 1),
                   "grade": r[4] or "", "batch": r[7] or ""})
wb.close()
print("语料条数:", len(corpus), "加权总量:", sum(c["n"] for c in corpus))

# ---------- 全量判定 ----------
cfg = server.load_config()
res = []  # (corpus, intent, why)
for c in corpus:
    t, why = server.detect_intent(c["text"], cfg)
    res.append((c, t, why))

cnt = collections.Counter()
weighted = collections.Counter()
variant_rec = 0
ma_tail = 0
for c, t, why in res:
    tid = t["id"] if t else "None"
    cnt[tid] += 1
    weighted[tid] += c["n"]
    if t and t.get("_variant") == "rec":
        variant_rec += 1
    if "句尾是非问" in why:
        ma_tail += 1

# ---------- 漏词分析：落到 L5 默认且非吗尾的问句开头短语 ----------
STOP = {"孩子", "我家", "请问", "老师", "我们", "现在", "想问", "咨询", "麻烦", "你好",
        "您好", "家长", "宝宝", "娃", "家里", "最近", "想咨询", "想请问", "问下", "请教"}
lead_c = collections.Counter()
miss_texts = []
for c, t, why in res:
    if why.startswith("未命中") and t and t["id"] == "L5":
        miss_texts.append(c["text"])
        q = re.sub(r"^[？?!！，。\s]+", "", c["text"])
        for L in (2, 3, 4):
            w = q[:L]
            if w and w[0] not in "的了啊呀呢吧":
                lead_c[w] += 1
top30 = [(w, n) for w, n in lead_c.most_common(60)
         if not any(w.startswith(s) or s in w for s in STOP)][:30]

# ---------- 错判抽查（每类 15 条，按出现次数降序） ----------
by_intent = collections.defaultdict(list)
for c, t, why in res:
    if t:
        by_intent[t["id"]].append(c)
samples = {}
for tid, items in by_intent.items():
    samples[tid] = sorted(items, key=lambda x: -x["n"])[:15]

# ---------- 写语料 dump（聚类脚本用） ----------
with open(DUMP, "w", encoding="utf-8") as f:
    json.dump(corpus, f, ensure_ascii=False)

# ---------- 报告 ----------
L = []
L.append("# 离线评测报告：7178 条真实提问 × detect_intent（v1）\n")
L.append("> 数据源：家长测评开放题拆条语料（%d 条，加权 %d 次）。判定为纯词根、零 LLM。" % (len(corpus), sum(c['n'] for c in corpus)))
L.append("\n## 一、五类判定分布\n")
L.append("| 类型 | 条数 | 占比 | 加权（含相同提问） | 加权占比 |")
L.append("|---|---|---|---|---|")
total = len(res)
for tid in ["L1", "L2", "L3", "L4", "L5"]:
    name = {"L1": "检核/求证", "L2": "决策/对比", "L3": "原因/依据", "L4": "概念/信息", "L5": "方案/行动"}[tid]
    L.append("| %s %s | %d | %.1f%% | %d | %.1f%% |" % (
        tid, name, cnt[tid], 100.0 * cnt[tid] / total, weighted[tid], 100.0 * weighted[tid] / sum(weighted.values())))
L.append("\n- L4R 资源推荐型变体触发：%d 条（占 L4 %.0f%%）" % (variant_rec, 100.0 * variant_rec / max(cnt["L4"], 1)))
L.append("- 吗尾兜底触发：%d 条" % ma_tail)
L.append("- 未命中任何词根（掉 L5 兜底）：%d 条，占 %.1f%%" % (len(miss_texts), 100.0 * len(miss_texts) / total))

L.append("\n## 二、漏词候选 top30（L5 兜底问句的开头短语）\n")
L.append("| 开头短语 | 条数 | 建议 |")
L.append("|---|---|---|")
for w, n in top30:
    L.append("| %s | %d | （人工判断） |" % (w, n))

L.append("\n## 三、每类高频样本（人工核对判定，每类 15 条）\n")
for tid in ["L1", "L2", "L3", "L4", "L5"]:
    L.append("\n### %s\n" % tid)
    for c in samples[tid]:
        L.append("- [%s×%d] %s" % (c["tag"], c["n"], c["text"]))

L.append("\n## 四、结论待填\n")
L.append("- 分布是否符合预期：\n- 漏词中值得进词表的：\n- 错判模式：\n")

with open(OUT_MD, "w", encoding="utf-8") as f:
    f.write("\n".join(L))
print("报告:", OUT_MD)
print("分布:", dict(cnt), "| L4R:", variant_rec, "| 吗尾:", ma_tail, "| L5兜底漏词池:", len(miss_texts))
