# -*- coding: utf-8 -*-
"""语料语义聚类：TF-IDF 并近似重复 -> bge-small-zh 向量余弦连通成簇。
运行环境：D:/项目/261106/rag/kotaemon/.venv/Scripts/python.exe（sklearn + fastembed）。
输入 _corpus_dump.json，输出 _clusters.json。"""
import json, collections, sys

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import linear_kernel
from scipy.sparse.csgraph import connected_components
from scipy.sparse import csr_matrix

DUMP = r"D:\项目\261106\doc\整理\_corpus_dump.json"
OUT = r"D:\项目\261106\doc\整理\_clusters.json"
EMB_CACHE = r"D:\项目\问答机器人\kotaemon\ktem_app_data\huggingface"

corpus = json.load(open(DUMP, encoding="utf-8"))
texts = [c["text"] for c in corpus]
print("输入:", len(texts))

# ---------- 阶段 A：TF-IDF char 1-2gram 并近似重复 ----------
vec = TfidfVectorizer(analyzer="char", ngram_range=(1, 2), min_df=2)
X = vec.fit_transform(texts)
edges = []
for s, e in [(0, len(texts))]:
    sim = linear_kernel(X[s:e], X)
    for i in range(sim.shape[0]):
        for j in range(i + 1, sim.shape[1]):
            if sim[i, j] > 0.92:
                edges.append((s + i, j))
g = csr_matrix((np.ones(len(edges)), (np.array([e[0] for e in edges]),
                                     np.array([e[1] for e in edges]))),
               shape=(len(texts), len(texts)))
n_comp, labels = connected_components(g, directed=False)
groups = collections.defaultdict(list)
for idx, lb in enumerate(labels):
    groups[lb].append(idx)
merged = []
for members in groups.values():
    items = [corpus[i] for i in members]
    rep = max(items, key=lambda x: len(x["text"]))["text"]
    merged.append({"text": rep, "n": sum(x["n"] for x in items),
                   "grade": items[0]["grade"], "batch": items[0]["batch"],
                   "tag": collections.Counter(x["tag"] for x in items).most_common(1)[0][0],
                   "members": [x["text"] for x in items]})
print("TF-IDF 合并后:", len(merged))

# ---------- 阶段 B：embedding 语义聚类 ----------
import os
EMB_NPY = r"D:\项目\261106\doc\整理\_emb_cache.npy"
if os.path.exists(EMB_NPY):
    vecs = np.load(EMB_NPY)
    print("embedding 缓存命中:", vecs.shape)
else:
    from fastembed import TextEmbedding
    model = TextEmbedding("BAAI/bge-small-zh-v1.5", cache_dir=EMB_CACHE)
    vecs = np.array(list(model.embed([m["text"] for m in merged])))
    np.save(EMB_NPY, vecs)
    print("embedding 完成:", vecs.shape)
vecs /= (np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-9)
sim = vecs @ vecs.T
np.fill_diagonal(sim, 0)
for th in (0.90, 0.92, 0.93, 0.94, 0.95):
    gi = csr_matrix((np.ones((sim > th).sum()), np.where(sim > th)),
                    shape=sim.shape)
    n, lab = connected_components(gi, directed=False)
    sizes = collections.Counter(lab)
    big = sum(1 for s in sizes.values() if s >= 3)
    print("阈值 %.2f -> 簇 %d 个，其中 >=3 变体 %d 个，最大簇 %d" % (th, n, big, max(sizes.values())))
TH = 0.93
gi = csr_matrix((np.ones((sim > TH).sum()), np.where(sim > TH)), shape=sim.shape)
n, lab = connected_components(gi, directed=False)

clusters = collections.defaultdict(list)
for idx, lb in enumerate(lab):
    clusters[lb].append(merged[idx])
out = []
for members in clusters.values():
    members.sort(key=lambda x: -x["n"])
    out.append({
        "rep": max(members, key=lambda x: len(x["text"]))["text"],
        "variants": len(members),
        "n_weighted": sum(m["n"] for m in members),
        "tag": collections.Counter(m["tag"] for m in members).most_common(1)[0][0],
        "grades": collections.Counter(m["grade"] for m in members if m["grade"]).most_common(5),
        "questions": [m["text"] for m in members],
    })
out.sort(key=lambda x: (-x["variants"], -x["n_weighted"]))
json.dump({"threshold": 0.85, "total_merged": len(merged), "clusters": out},
          open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
top50_cov = sum(c["variants"] for c in out[:50]) / len(merged)
print("簇总数:", len(out), "| Top50 变体覆盖率: %.1f%%" % (100 * top50_cov))
print("Top10:")
for c in out[:10]:
    print("  [%d 变体] %s | %s" % (c["variants"], c["rep"][:30], c["tag"]))
