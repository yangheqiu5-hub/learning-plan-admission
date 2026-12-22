# 0095 Embedding 模型升级（bge-m3）暂缓——等云端内存

- 状态：**暂缓**（2026-12-18 评估；阻塞项：云端 1.9 GiB 内存；触发条件：云端升内存后重评）
- 相关：ADR-0089（检索引擎参数与第二路与语义判定）、ADR-0023（混合检索）、ADR-0060（切块粒度）
- 改动：无（本次不实施）；新增本 ADR（+ 评估报告 `embed_eval_report.md`，未入 git）

## 大白话版（供人工核验）

检索准不准，一半取决于把每段话变成「向量」用的那个模型（embedding 模型）。2026-12-18 有人拿三类问题、18340 段语料做了评测：现在用的 bge-small 命中率 59%，换成 bge-m3 能到 66.4%（长问题上优势更大），真实 22 题也涨了 9 个百分点——**结论方向是可信的，换确实更好**。但现在这台云服务器只有 **1.9 GB 内存**，光现在这个模型的桥接进程就占了 1.16 GB；换 bge-m3 光模型本身就要 2.1 GB，**必然内存爆掉**（bge-base 要 1.17 GB 也装不下）。所以决定**先不换**，等换成内存更大的云服务器（建议 8 GB 起步）再动手。今天把评测结论、换的时候要改哪些地方、怎么验证都记在这里，将来照着做就行。

## 背景

- **评测报告**：`embed_eval_report.md`（仓库根，2026-12-18 由并行会话生成；当前 untracked）。结论：bge-m3 Recall@10 66.4% / MRR 0.424 > bge-base 62.0% / 0.368 > bge-small（现网）59.0% / 0.340；真实 22 题文件级 hit@10 从 54.5%→63.6%。
- **方法来源**：Timescale《Finding the Best Open-Source Embedding Model for RAG》中译（https://mp.weixin.qq.com/s/JWEwwo5WN5ou8zzPFSqUBQ）。原文在英文语料（Paul Graham 散文）上比 nomic-embed-text / mxbai-embed-large / bge-m3 三个模型，结论 bge-m3 72% 最高。评测报告沿用了它的五类问题法（short/long/direct/implied/unclear）+ top-10 命中率，搬到中文语料并补测中文 bge-small/base 对照。
- **现网 embedding**：`BAAI/bge-small-zh-v1.5`（512 维，24M 参数）——kotaemon fastembed 0.4.2 内置；模型已 seed 到 `ktem_app_data/huggingface/fast-bge-small-zh-v1.5/`（flowsettings.py:68 注释：fastembed 只声明 GCS 源，由 `eval/set_embedding.py` 从 HF 种入）。
- **云端资源实测（2026-12-18）**：总内存 1.9 GiB / used 1.2 GiB / available 591 MiB（swap 6 GB 已用 120 MB）；桥接进程 RSS **1.16 GB**（含 kotaemon 全栈+索引，比报告里单测的 453 MB 高）；app RSS 10.7 MB；磁盘 40G 用 21G，docstore 5.1 GB。
- **报告的可复现性缺口**：报告引用的 `rag/eval/embed_lib.py`、`rag/eval/calib_cpu.py`、`rag/rebuild_vectors.py` 在仓库中**均不存在**（`rag/eval/` 目录也没有），数字无法在本仓复现。`docs/eval/file_gold.json`（22 题）存在。

## 决策

1. **暂不更换**线上 embedding 模型。理由：云端内存装不下（见上「云端资源实测」），换 bge-base 或 bge-m3 都会 OOM；换模型的收益（dense 单路 +7.4pp）不足以支撑先升配服务器。
2. **触发条件**：云端内存升到 **≥ 4 GB（建议 8 GB）**后重新评估。若只升到 4 GB：m3（模型 2.1 GB）+ kotaemon 全栈（1.16 GB 现网口径）仍紧张，需实测再定；8 GB 可放心上 m3。
3. **换时的目标模型**：优先 **bge-m3**（1024 维）；bge-base（768 维）只作为内存不够时的退档，收益 +2.1pp 但同样超预算。
4. **换模型必做清单**（按序执行，缺一不可）：
   1. 让做评测的会话把 `embed_lib.py` / `calib_cpu.py` / `rebuild_vectors.py` 落盘（当前不在仓库，无法复现评测与重算）；
   2. fastembed 0.4.2 不内置 bge-base/bge-m3 → 把评测的 ONNX runner 包成 kotaemon `Embeddings` 类，或升级 fastembed 并在索引配置里注册；注意 `rag/kotaemon/.venv` 的 editable 映射坑（改 `libs/` 不生效，见 AGENTS.md）；
   3. `rebuild_vectors.py --drop` 全量重算：18340 chunk，维度 512→1024，Chroma/LanceDB 集合必须重建；CPU 编码实测 2.31 段/秒 ≈ **132 分钟**（GPU 30 段/秒 ≈ 10 分钟，仅开发机可用）；磁盘需预留（docstore 现 5.1 GB）；
   4. 索引配置的 `embedding` 名改掉，重启桥接；
   5. 运维阈值 `ops.bridge_rss_mb=1400` 按换后实测调整（m3 估计 2.5 GB+），否则体检卡天天告警；
   6. 验证：`/health` 的 `vector_ok` + canary（固定查询「北京市义务教育入学政策」top1 应 0.78 以上）；`docs/eval/file_gold.json` 22 题文件级回归；三题 E2E（含升学政策入口两题）。
5. **上线前必须 A/B**：评测只测 dense 单路；现网是 hybrid（向量+FTS RRF）+ 配额 + 挑证模型，dense 的 +7.4pp 会被下游摊薄。换模型后要用 `qc_rag_mode_eval.py`/`qc_rank_diag.py` 做 A/B，确认最终证据质量确有提升再全量（ADR-0023 的教训：单路指标不等于链路指标）。
6. **口径提醒**：评测问题由 LLM 从 chunk 生成，存在词面重叠偏好；真实家长问题多为多条件口语长句，绝对值会低于报告，模型间相对排序通常稳定。真实 22 题样本小（1 题=4.5pp），只作方向参考。

## 后果

- 线上检索质量维持现状（bge-small）；本次不动任何运行时代码与索引。
- 待办（未来会话接手时按此执行）：①评测/重算脚本落盘；②云端升内存；③按「换模型必做清单」切换 + A/B。
- 本 ADR 与 `embed_eval_report.md` 建议一起入 git（报告当前 untracked），避免将来只有结论没有数据。
- **2026-12-18 晚补充**：第 ② 项「云端升内存」已启动。升配目标档、内存实测账、以及「重算放本地不在服务器」「fastembed 需注册 bge-m3」「fp32 外部权重漏加载会静默产出垃圾向量」等执行细节，见 `docs/云端升配与Embedding模型切换方案.md`。另更正一处既有误述：`.memsearch/memory/2026-12-16.md:71` 称「向量库是 LanceDB」，实为**向量库 Chroma、文档库 LanceDB**（以 `rag/kotaemon/flowsettings.py:283-289` 为准），故本 ADR 第 27 行「Chroma/LanceDB 集合必须重建」只有 Chroma 那半句有效。
