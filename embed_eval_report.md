# Embedding 模型检索评测报告（启程 · 学业规划助手语料）

- 生成时间：2026-12-18 14:51:39
- 语料：docstore `index_1` 全量 18340 chunk（1045 个文件）
- 问题集 A（chunk 级）：100 个 chunk × 五类问题 = 1000 题，ground truth = 源 chunk（LLM 生成，seed=42）
- 问题集 B（真实问题，辅助）：docs/eval/file_gold.json 的 22 题，文件级命中（期望子串出现在文件名里）
- 口径：chunk 文本截断 512 token；三个模型同一套 ONNX runner（CLS pooling + L2 归一化）；top_k 在全量 18340 chunk 中取；全量编码用 DirectML GPU（向量与 CPU 逐条比对一致），速度与单条查询延迟另给线上 CPU 口径（24 线程，见 `calib_cpu.py`）。

## 总表

| 模型 | 维度 | 参数量 | CPU 编码(段/秒) | CPU 全量重算 | 进程 RSS | Recall@1 | Recall@5 | Recall@10 | Recall@30 | MRR@10 | 真实22题 hit@1 / @3 / @10 | CPU 单条查询(中位) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| BAAI/bge-small-zh-v1.5 | 512 | 24M | 42.00 | 7 分钟 | 453 MB | 22.9% | 49.4% | 59.0% | 72.2% | 0.340 | 45.5% / 45.5% / 54.5% | 2.0 ms |
| BAAI/bge-base-zh-v1.5 | 768 | 102M | 6.45 | 47 分钟 | 1173 MB | 25.0% | 52.3% | 62.0% | 73.0% | 0.368 | 36.4% / 45.5% / 50.0% | 11.8 ms |
| BAAI/bge-m3 | 1024 | 568M | 2.31 | 132 分钟 | 2085 MB | 31.4% | 57.9% | 66.4% | 78.9% | 0.424 | 45.5% / 54.5% / 63.6% | 37.7 ms |

注：全量编码（GPU）实测速度 BAAI/bge-small-zh-v1.5 339.9 段/秒、BAAI/bge-base-zh-v1.5 75.2 段/秒、BAAI/bge-m3 30.2 段/秒；GPU 仅用于加速评测，线上仍是 CPU。

## 按问题类型（Recall@10 / MRR@10）

| 模型 | short | long | direct | implied | unclear |
|---|---|---|---|---|---|
| BAAI/bge-small-zh-v1.5 | 51.8% / 0.305 | 72.4% / 0.440 | 64.0% / 0.406 | 54.2% / 0.299 | 52.7% / 0.251 |
| BAAI/bge-base-zh-v1.5 | 55.8% / 0.320 | 74.9% / 0.491 | 67.0% / 0.392 | 54.2% / 0.319 | 58.2% / 0.318 |
| BAAI/bge-m3 | 61.8% / 0.368 | 78.9% / 0.548 | 69.0% / 0.477 | 59.2% / 0.372 | 63.2% / 0.358 |

按类型 Recall@1：

| 模型 | short | long | direct | implied | unclear |
|---|---|---|---|---|---|
| BAAI/bge-small-zh-v1.5 | 19.6% | 30.6% | 30.0% | 19.4% | 14.9% |
| BAAI/bge-base-zh-v1.5 | 20.6% | 36.7% | 26.0% | 21.4% | 20.4% |
| BAAI/bge-m3 | 26.1% | 43.2% | 37.0% | 26.4% | 24.4% |

## 相似度分布（评估现网「全负分→degraded」阈值）

| 模型 | top1 均值 | top1 P5 | top1 中位 | top1 最小 | top1≤0 占比 | top1≤0.2 占比 | top1-top2 间隔均值 |
|---|---|---|---|---|---|---|---|
| BAAI/bge-small-zh-v1.5 | 0.690 | 0.572 | 0.693 | 0.447 | 0.0% | 0.0% | 0.015 |
| BAAI/bge-base-zh-v1.5 | 0.678 | 0.549 | 0.688 | 0.397 | 0.0% | 0.0% | 0.015 |
| BAAI/bge-m3 | 0.697 | 0.585 | 0.700 | 0.435 | 0.0% | 0.0% | 0.019 |

现网 canary 探针（固定查询「北京市义务教育入学政策」，`rag_bridge.py:_canary_probe` 判据：top 分数 > 0 即通过）：

| 模型 | canary top1 | top5 均值 | 正分 chunk 占比 | 是否通过 |
|---|---|---|---|---|
| BAAI/bge-small-zh-v1.5 | 0.775 | 0.767 | 100.0% | ✅ |
| BAAI/bge-base-zh-v1.5 | 0.790 | 0.776 | 100.0% | ✅ |
| BAAI/bge-m3 | 0.798 | 0.787 | 100.0% | ✅ |

## 结论与建议

- 综合最强：**BAAI/bge-m3**（Recall@10 66.4%，MRR@10 0.424；基线 BAAI/bge-small-zh-v1.5 为 59.0% / 0.340，提升 +7.4 个百分点；Recall@1 +8.5 个百分点）。真实 22 题文件级 hit@10 也从 54.5% 到 63.6%。
- BAAI/bge-small-zh-v1.5：CPU 编码 42.00 段/秒（全量 18340 段约 7 分钟），CPU 单条查询 2.0 ms，进程 RSS 453 MB，top1 最小相似度 0.447、top1≤0 占比 0.0%。
- BAAI/bge-base-zh-v1.5：CPU 编码 6.45 段/秒（全量 18340 段约 47 分钟），CPU 单条查询 11.8 ms，进程 RSS 1173 MB，top1 最小相似度 0.397、top1≤0 占比 0.0%。
- BAAI/bge-m3：CPU 编码 2.31 段/秒（全量 18340 段约 132 分钟），CPU 单条查询 37.7 ms，进程 RSS 2085 MB，top1 最小相似度 0.435、top1≤0 占比 0.0%。
- 分类型看，BAAI/bge-m3 在五类问题上全部领先基线：short +10.1pp、long +6.5pp、direct +5.0pp、implied +5.0pp、unclear +10.4pp；三类模型都是 long 最好、implied/unclear 最差（和原文结论一致：含糊问题靠澄清，不靠换模型）。
- 线上延迟与内存：三个模型 CPU 单条查询都在 40ms 以内（LLM 生成是秒级），换模型不影响首字延迟；代价在**一次性重算**与**常驻内存**——`ops.bridge_rss_mb=1400` 的运维阈值按现网 bge-small-zh 标定，换成 bge-base-zh / bge-m3 后桥接进程 RSS 会涨到约 1.2GB / 2.1GB（实测），需同步调阈值或接受告警。
- 集成注意：当前 kotaemon 的 fastembed 0.4.2 只内置 `BAAI/bge-small-zh-v1.5`，bge-base-zh / bge-m3 都不在支持列表里，需要把 `rag/eval/embed_lib.py` 的 ONNX runner 包成 kotaemon Embeddings 类（或在独立 venv 升 fastembed），并在索引配置里注册新 embedding 名。
- 换模型必做：① `rag/rebuild_vectors.py --drop` 全量重算向量（维度 512→768/1024，Chroma 集合必须重建）；② 改索引配置的 `embedding` 名；③ 调整 `ops.bridge_rss_mb`；④ 三个模型 canary 探针（固定查询「北京市义务教育入学政策」）top1 都在 0.78 以上、top1≤0 占比 0%，现网「全负分→degraded」判据不受影响，但切换后仍应重启桥接看一次 `/health` 的 `vector_ok`。
- 口径限制：问题由 LLM 从 chunk 原文生成，虽已要求换说法，仍可能存在词面重叠，对词面匹配强的模型略有利；真实家长问题多为多条件、口语化长句，绝对值会低于本表，但模型间相对排序通常稳定；真实 22 题样本小（1 题之差就是 4.5pp），只作方向性参考；本表只测 dense 向量单路，不含 FTS / 配额 / 挑证等后处理。
