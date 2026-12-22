# 云端升配与 Embedding 模型切换方案（启程 · 学业规划助手）

- 生成时间：2026-12-18
- 触发来源：用户决定「先升云端内存，再换 embedding 模型」，需要重新核对服务器选型
- 关联：ADR-0095《Embedding 模型升级（bge-m3）暂缓——等云端内存》、`embed_eval_report.md`、`docs/adr/0037-云端运维底座.md`、`docs/adr/0038-隧道接入与来源判定.md`
- 本文所有云端数据均为 **2026-12-18 17:29 直连服务器实测**（`ssh ubuntu@152.136.116.58`），非估算

---

## 0. 一句话结论

| 项 | 结论 |
|---|---|
| **之前那份阿里云轻量选型表还适不适用** | **不适用**（那是给 `edu-harness` 那个 DSH/Node 项目做的，261106 是完全不同的技术栈）；但里面的**方法论**（内存 > 磁盘 > 带宽、流量结构、备案卡点）依然成立 |
| **该怎么做** | **不换云，原地调腾讯云 CVM 规格。**目标档 **4 核 8 GB / 100 GB 磁盘**；最低可行档 **4 核 4 GB / 60 GB**（仅当走 int8 量化 bge-m3 时） |
| **核数要不要加** | **不是瓶颈**——全量重算放本地开发机（有 DirectML GPU，10 分钟跑完），服务器只做查询侧编码，2 核够用 |
| **磁盘必须一起升** | 现在 40 G / 已用 21 G，bge-m3 权重 2.27 GB + Chroma 新旧集合并存会撞 80% 水位 → **80–100 G** |
| **升配之外必须一起改的** | **7 件事**（见 §7），其中 fastembed 注册与 `ops.bridge_rss_mb` 标定是硬前提，漏了会**静默出错或天天告警** |
| **最省事的组合** | 升 **4 核 8 GB / 100 GB** + 走 **int8 量化 bge-m3** + 本地重建索引上传 → 服务器只装 int8 模型（~600 MB），内存余量最大、查询最快、磁盘占用最小 |

---

## 1. 现网实测基线（2026-12-18 17:29 直连读取）

| 维度 | 实测值 | 来源 |
|---|---|---|
| 云厂商 / 机型 | **腾讯云 CVM**（`/sys/devices/virtual/dmi/id/product_name` = `CVM`），北京 | SSH `lscpu` / DMI |
| 公网 IP | `152.136.116.58`（腾讯云 AS45090） | `deploy/push.sh:22`、ipinfo |
| CPU | **2 vCPU**，Intel Xeon Gold 6148 @ 2.40GHz，**1 线程/核** | `lscpu` |
| 内存 | **1963 MB**（1.9 GiB），used 1212 / available 578 | `free -m` |
| Swap | **6143 MB**（已用 93 MB） | `free -m` |
| 磁盘 | `/dev/vda2` **40 G**，已用 **21 G**，剩 **18 G**（55%） | `df -h /` |
| OS / Python | Ubuntu 22.04.5 LTS / **Python 3.10.12**（ kotaemon venv 同版本） | `/etc/os-release`、`python3 --version` |
| 进程 | `rag_bridge.py` RSS **994 MB**；`server.py` RSS **38 MB** | `ps -eo pid,rss,args` |
| 目录体积 | `/opt/qicheng/rag` **8.0 G**（其中 `ktem_app_data` **5.5 G**）、`qicheng-consult` 24 M、`doc` 46 M、`nltk_data` 15 M | `du -sh` |
| 向量库 | **ChromaVectorStore（生效）**，文档库 LanceDBDocumentStore | `rag/kotaemon/flowsettings.py:283-289` |
| 关键依赖 | fastembed **0.4.2**、onnxruntime 1.19.2、lancedb 0.25.1、llama-index-core 0.10.68.post1、numpy 2.2.6 | `pip list` |
| 服务 | `qicheng-app.service`(8779)、`qicheng-bridge.service`(7871)、`qicheng-probe.timer`(5 分钟)、`qicheng-logretention.timer` | `systemctl list-units` |
| 对外入口 | **无 nginx / 无域名 / 无证书**，HTTP 明文直连 `http://152.136.116.58:8779/`；管理台走 SSH 隧道 `-L 18779:8779` | `.workbuddy/memory/2026-12-09.md:5`、`deploy/admin_tunnel.bat:14` |
| 流量量级 | 极低：12-09 全天 7 条真实提问；无并发上限、无上游限流退避 | `.workbuddy/memory/2026-12-09.md:9`、PRD:1940 |

> ⚠️ **一处需要更正的既有记录**：`.memsearch/memory/2026-12-16.md:71` 写「向量库是 LanceDB，不是 Chroma」，与代码不符。`flowsettings.py:284` 把 `LanceDBVectorStore` 注释掉了，**生效的是 `ChromaVectorStore`**；LanceDB 是**文档库**。ADR-0095 第 27 行「Chroma/LanceDB 集合必须重建」只有 Chroma 那半句有效。**换模型时 Chroma 集合必须重建（维度 512→1024 不能 upsert）。**

---

## 2. 之前那份调研（针对 `edu-harness`）还适不适用

之前那份 `edu-harness/docs/服务器选型对照表.md` 推的是「阿里云轻量 2 核 4 G / 50 GiB / 200 Mbps 峰值 / 不限流量 / 379 元/年」，推导链是：DSH 每会话 spawn 一条子进程 300–500 MB + 每进程常驻一份 BM25 索引 32–54 MB。

**261106 根本不满足那条推导链的前提**：

| 推导前提（edu-harness） | 261106 实际 |
|---|---|
| 每浏览器会话 spawn 一条 DSH 子进程 | 无。常驻只有 2 个 Python 进程（bridge 994 MB + app 38 MB） |
| 每进程常驻一份 BM25 词频表（32–54 MB） | 无 BM25。Chroma 向量 + LanceDB 文档库 + FTS |
| 内存随并发线性增长 | 内存是**固定开销**，与并发基本无关 |
| 流量会打满出口、挤断 SSE | 流量极低（12-09 全天 7 条提问） |

**所以：**

| 之前结论 | 对 261106 的判定 |
|---|---|
| 阿里云轻量 2 核 4 G / 379 元/年 | ❌ **不适用**。迁云 = 换 IP + 重备案 + 重做 SSH key + 搬 8 G 索引 + 停机。为了省几百块/年不值得 |
| 「内存 > 磁盘 > 带宽」的资源优先级 | ✅ **依然成立**，而且本项目内存瓶颈更极端 |
| 固定带宽 + 流量包（CVM 3–5 M + 0.8 元/GB） | ✅ **依然成立**。当前流量极低，**带宽不用动**，升配时别降带宽 |
| ICP 备案提醒 | ⚠️ **是下一个卡点，不是这次的**。现在无域名、明文 HTTP 直连 IP；将来接小程序/公众号域名必须先备案 |
| 视频走对象存储 + CDN，不走服务器 | ✅ **依然成立**（如果之后做内容网站） |
| 「不换检索引擎，不上向量库/ES」 | ✅ **已经满足**（Chroma + LanceDB），不用动 |
| 「2 核 4 G 是内存下限」 | ⚠️ **数字要重算**，见 §3 |

---

## 3. 三档 embedding 的内存账（实测数据推算）

**推导式**：`bridge RSS ≈ 模型常驻 + 541 MB`（541 MB = 实测 994 MB 总 RSS − bge-small 单测 453 MB，即 kotaemon 全栈 + Chroma 索引 + FTS + Python 运行时）

| 方案 | 模型维度 | 模型常驻（实测） | bridge RSS 推算 | +35% 余量 + OS 400 MB | **4 G 够吗** | **8 G 够吗** |
|---|---|---|---|---|---|---|
| `bge-small-zh-v1.5`（现网） | 512 | 453 MB | 994 MB（实测） | ~1.7 GB | ✅ 宽裕 | ✅ |
| `bge-base-zh-v1.5` fp32 | 768 | 1173 MB | ~1.67 GB | ~2.65 GB | ✅ 够 | ✅ |
| **`bge-m3` fp32**（评测口径） | 1024 | **2085 MB** | ~2.56 GB | **~3.86 GB** | ⚠️ **勉强**（重建期会 OOM） | ✅ 稳 |
| **`bge-m3` int8 量化**（新增选项） | 1024 | **~980 MB** | **~1.52 GB** | **~2.45 GB** | ✅ **舒服** | ✅ 很宽裕 |

**对照 ADR-0095 第 22 行的判断**（「≥4 GB，建议 8 GB」）——本次实测数据**完全支持这个结论**，且补上了 ADR 没写的一档：**int8 量化 bge-m3 是把门槛从 8 G 拉回 4 G 的最短路径**。

### 3.1 int8 量化 bge-m3：收益与代价

**收益**
- 权重文件 ~600 MB（fp32 是 `model.onnx` 0.7 MB 骨架 + `model.onnx_data` **2.27 GB** 权重，external-data 格式）
- 常驻内存 ~980 MB（fp32 2085 MB）
- 查询延迟约为 fp32 的 **1/2.3 ~ 1/3**（实测公开案例：40 字查询 fp32 48 ms → int8 21 ms；800 字 460 ms → 153 ms）
- ONNX 量化版专门为 CPU 优化，模型文件可从 `gpahal/bge-m3-onnx-int8` 取

**代价**
- **量化后向量变了，ADR-0095 的评测数字不能直接套用，必须重跑评测**（+7.4pp 是 fp32 的结论）
- 必须在 fastembed 里显式注册该量化模型（内置清单里没有）

---

## 4. 规格建议

| 优先级 | 配置 | 磁盘 | 带宽 | 适用条件 |
|---|---|---|---|---|
| ⭐ **推荐** | **4 核 8 GB** | **100 GB** | 保持现状（3–5 M 固定 + 流量包） | 走 fp32 bge-m3（沿用评测口径）；或走 int8 但想留足后续余量（重排、语料扩容、多实例） |
| **最低可行** | **4 核 4 GB** | **60 GB** | 同上 | 只走 **int8** bge-m3；fp32 m3 在重建期会 OOM |
| 不推荐 | 2 核 4 GB | 60 GB | 同上 | 能跑，但核数在「必须在服务器上重建」时会变 27 小时；且 `hc_probe` 的 `cpu_load_1m` 阈值 4.0 在 2 核上很容易触发 |
| ❌ | 维持 2 核 2 GB | 40 GB | 同上 | int8 m3 的 bridge ≈1.52 GB + OS 0.4 GB ≈ 1.92 GB > 1963 MB → 必然 swap 抖动，检索变慢、探针告警 |

**磁盘为什么必须一起升**
- bge-m3 fp32 权重 2.27 GB 要落在服务器（`HF_HUB_OFFLINE=1`，systemd unit 里写死，必须预置到本地缓存目录）
- 重建期 Chroma 新旧集合并存 + docstore 5.5 G
- 现在 40 G / 21 G 已用 → 剩 18 G，装完模型只剩 15.7 G，重建期必撞 `disk_free_pct` 阈值（10%）
- **80 G 够用，100 G 从容**

---

## 5. 核数的真相：全量重算不要在服务器上做

| 重算位置 | bge-m3 fp32 速度 | 18,340 段全量重算耗时 |
|---|---|---|
| 评测开发机（24 线程） | 2.31 段/秒 | 132 分钟 |
| **现服务器（2 vCPU）** | ≈ 0.19 段/秒（线性折算） | **≈ 27 小时** |
| 升到 4 核 | ≈ 0.39 段/秒 | ≈ 13.5 小时 |
| 升到 8 核 | ≈ 0.77 段/秒 | ≈ 7 小时 |
| **本地开发机（DirectML GPU）** | **30.2 段/秒** | **≈ 10 分钟** |

**评测报告第 7 行已经写明**：全量编码用 DirectML GPU，「向量与 CPU 逐条比对一致」。也就是说 **GPU 算出来的向量和线上 CPU 算的是同一批数**，完全可以在本地重建后直接上传。

**结论**：
1. **重算放本地**，服务器只承担「查询侧编码」——单条 37.7 ms（fp32）/ 更低（int8），对家长请求完全够
2. 这样**服务器核数不构成瓶颈**，2 核都能跑。核数只是「万一必须在服务器上重建」时的保险
3. 这也顺带避免了「重建 27 小时期间线上服务不可用」的问题

---

## 6. 升配方式：腾讯云 CVM 原地变配（不要换机）

**这台是 CVM，不是轻量服务器**（DMI `product_name=CVM`）。差别很关键：

| 方式 | 数据 | IP | 停机 | 备案 | 索引/角标 |
|---|---|---|---|---|---|
| **CVM 原地变配**（推荐） | **数据盘保留** | 不变 | 一次重启（分钟级） | 不受影响 | 不受影响 |
| 换新机器重装 | 要搬 8 G `ktem_app_data` | 变 | 长 | 要重做 | ⚠️ 见下方踩坑 |

**换机/重装的老坑（`docs/internal/项目记忆.txt:1031`）**：「换机/重装必须同步这两份清单（`/opt/qicheng/kb` 的 sources.jsonl 与入库清单），否则角标全部不可点」。**原地变配不走这条路**（磁盘不动、路径不变），这是选 CVM 变配而不是换机的重要理由。

**升配时的检查清单**
1. 变配前：`systemctl stop qicheng-app qicheng-bridge`，确认 `/opt/qicheng` 已在**数据盘**上（若系统盘会随实例重建，必须先迁到数据盘）
2. 变配后：核对 `free -m`、`df -h /`、`nproc`，重启两个服务，跑 `curl 127.0.0.1:8779/api/health` 和 `127.0.0.1:7871/health`
3. 确认 `qicheng-probe.timer` 正常（每 5 分钟一次）
4. 确认 `/opt/qicheng/kb` 的 sources.jsonl 与入库清单仍在（防老坑）

**价格**：CVM 升配按「配置差价」补，比新购同配置便宜；具体数字以控制台「升级实例配置」页面为准（本机无云厂商 API 工具，无法代查，也无法代下单——支付必须本人操作）。**先看控制台里同族实例（S5/S6）2 核 2 G → 4 核 8 G 的差价再决定**，不要按任何人的估算下单。

---

## 7. 升配之外必须一起改的 7 件事（漏了会静默出错）

### ① fastembed 0.4.2 不认识 bge-m3，必须手工注册

**Python fastembed 的官方支持模型清单里没有 bge-m3**（清单止于 `intfloat/multilingual-e5-large`，见 https://qdrant.github.io/fastembed/examples/Supported_Models/）。所以 ADR-0095 第 4.2 条成立，必须：

```python
from fastembed import TextEmbedding
from fastembed.common.model_description import PoolingType, ModelSource

TextEmbedding.add_custom_model(
    model="BAAI/bge-m3",
    pooling=PoolingType.CLS,      # bge-m3 是 CLS pooling，不是 MEAN
    normalization=True,            # L2 归一化
    dim=1024,
    sources=ModelSource(hf="BAAI/bge-m3"),
    model_file="onnx/model.onnx",
    additional_files=["onnx/model.onnx_data"],   # ← 见 ②，漏了必炸
)
```

**版本坑**：最新版 fastembed 是 **0.10.0（2026-12-14 发布）**，但它 **要求 Python ≥ 3.11**，服务器是 **3.10.12**。升 fastembed 会连带升 Python，而 kotaemon venv 里锁的是 `llama-index-core 0.10.68.post1` + `lancedb 0.25.1` + `onnxruntime 1.19.2`——**动这一个 venv 的风险远大于换 embedding 本身**。

**推荐做法**：**不要动 kotaemon venv**。把 embedding 查询侧拆成一个独立小服务（独立 venv + 独立 fastembed + bge-m3），通过 HTTP 提供给 bridge；或至少用独立 venv 跑重建脚本，服务器侧保留 0.4.2 + 自定义模型注册（需先验证 0.4.2 的 `add_custom_model` 是否支持 `additional_files`，不支持就升级到能在 3.10 上跑的版本）。

### ② ⚠️ fp32 bge-m3 是 external-data 格式——漏文件会「加载成功但输出全是垃圾」

`BAAI/bge-m3` 的 fp32 ONNX 导出是**外置权重**格式：
- `onnx/model.onnx` —— 只有 ~0.7 MB 的**骨架**
- `onnx/model.onnx_data` —— **2.27 GB 真正的权重**

注册时漏掉 `additional_files=["onnx/model.onnx_data"]`，fastembed **只会拉到骨架，模型能加载、不报错、但吐出垃圾向量**。这是本方案里最危险的静默失败点。

**防护**：注册完先跑 canary——固定查询「北京市义务教育入学政策」，top1 相似度应 ≥ 0.78（评测报告第 47 行现网 bge-small 是 0.775，m3 是 0.798）。**若 top1 掉到 0.2 以下，几乎一定是权重没加载全。**

### ③ int8 量化版：更省，但要重跑评测

`gpahal/bge-m3-onnx-int8` 约 600 MB，常驻 ~980 MB。**但量化后向量变了，ADR-0095 的 +7.4pp 不能直接套用**，必须重跑一遍评测（问题集 A 1000 题 + 真实 22 题）。评测脚本 `rag/eval/embed_lib.py`、`calib_cpu.py`、`rebuild_vectors.py` **当前不在仓库里**（ADR-0095 第 17 行已记录），要一并补齐落盘。

### ④ `ops.bridge_rss_mb` 必须重标定，否则探针天天告警

`core/opsview.py:26-34` 的默认值 `bridge_rss_mb=1400` 是按 bge-small 标定的。换模型后：

| 方案 | bridge RSS | 建议阈值 |
|---|---|---|
| bge-base fp32 | ~1.7 GB | 2200 |
| bge-m3 fp32 | ~2.6 GB | 3200 |
| bge-m3 int8 | ~1.5 GB | 1900 |

`qicheng-probe.timer` **每 5 分钟**跑一次（`hc_probe.py`），阈值不改 → 告警刷屏（去抖 30 分钟一轮）。同时 `mem_available_mb` 默认 200 在 4 G 机器上偏松，建议按新规格重设。

### ⑤ Chroma 集合必须重建（维度 512→1024 不能 upsert）

生效的是 `ChromaVectorStore`（`flowsettings.py:283-289`），集合名 `index_1`，路径 `ktem_app_data/user_data/vectorstore/<project>`（`KH_VECTORSTORE_PROJECT=qicheng`）。**维度变了必须 drop + 重建集合**，不能增量写。

**最省事的路径**：本地重建 → 只上传新的 Chroma 集合目录 → 服务器重启桥接即生效。**docstore（原文 + 元数据）不用动**（原文没变，只是向量变了）——这能省掉「重建期 docstore 5.5 G 双份」的磁盘压力。

### ⑥ 重排继续保持关闭

`use_reranking=False` 是有意关的（`bge-reranker-base` 单次检索 > 2 分钟不返回，实测进程涨到 4 GB）。**这是 CPU 瓶颈不是内存瓶颈，升配救不了**，别在这次一起开。以后要开是另一个课题。

### ⑦ 评测脚本落盘 + A/B 验证

- 补齐 `rag/eval/embed_lib.py` / `calib_cpu.py` / `rebuild_vectors.py`（ADR-0095 第 4.1 条）
- **上线前必须 A/B**：评测只测 dense 单路，现网是 hybrid（向量+FTS RRF）+ 配额 + 挑证模型，dense 的 +7.4pp 会被下游摊薄。用 `qc_rag_mode_eval.py` / `qc_rank_diag.py` 做 A/B（ADR-0023 的教训：单路指标 ≠ 链路指标）
- 回归：`docs/eval/file_gold.json` 22 题文件级 + 三题 E2E

---

## 8. 执行顺序（分阶段，每阶段有验收判据）

### 阶段 0：升配（只动规格，不动代码）
1. 控制台看「升级实例配置」差价 → 升到 **4 核 8 GB / 100 GB**（或 int8 方案升 4 核 4 GB / 60 GB）
2. 停服务 → 变配 → 开机 → 起服务 → 跑两个 health
3. **验收**：`free -m` total ≥ 3900 MB（4 G 档）/ ≥ 7900 MB（8 G 档）；`df -h /` avail ≥ 45 G；两个服务 active；`hc_probe --verbose` 无告警

### 阶段 1：把评测脚本补齐落盘（本地，零风险）
4. 落 `rag/eval/embed_lib.py` / `calib_cpu.py` / `rebuild_vectors.py`
5. **验收**：能复现 `embed_eval_report.md` 的 bge-small 基线数字（Recall@10 59.0% / MRR 0.340），对不上先别往下走

### 阶段 2：本地重算 + 评测（不动线上）
6. 决定 fp32 还是 int8；下载模型；本地 GPU 全量重算 18,340 段
7. 重跑评测（fp32 走 A 集 1000 题 + 真实 22 题；int8 必须重跑，不能套用 fp32 数字）
8. **验收**：bge-m3 的 Recall@10 ≥ 61%（至少不低于 bge-base 的 62.0% 量级）；canary top1 ≥ 0.78

### 阶段 3：上传 + 切换
9. 本地生成新 Chroma 集合 → 打包上传 → 服务器 drop 旧集合 + 解包
10. 服务器装模型（预置到 fastembed 本地缓存目录，`HF_HUB_OFFLINE=1` 所以不能让它自己下）
11. 改索引配置的 embedding 名 → 改 `ops.bridge_rss_mb` → 重启桥接
12. **验收**：`/health` 的 `vector_ok=true`；canary top1 ≥ 0.78；22 题回归；`hc_probe --verbose` 无告警

### 阶段 4：链路 A/B（灰度）
13. 用 `qc_rag_mode_eval.py` / `qc_rank_diag.py` 对比换前/换后的最终证据质量
14. **验收**：确认最终证据质量确有提升再全量（不要只看 dense 指标）

### 回滚
- Chroma 集合是 drop + 重建，**重建前务必把旧集合目录改名备份**（`.trash-20261113` 已有先例），回滚 = 改回来 + 改回 embedding 名 + 重启
- docstore 不动，回滚不受影响

---

## 9. 风险与未知

| 风险 | 影响 | 处置 |
|---|---|---|
| fastembed 0.4.2 的 `add_custom_model` 不支持 `additional_files` | 无法加载 fp32 外部权重 | 改走 int8 量化版（单文件），或独立 venv 升级 fastembed |
| fp32 权重漏加载 | **静默产出垃圾向量，检索全面变差** | canary 探针（top1 < 0.2 立即回滚）；加载后必须比对 canary |
| 重建期 Chroma 新旧集合并存撞磁盘 | 服务异常 | 本地重建 + 只上传新集合（不动 docstore）；磁盘升到 80–100 G |
| `hc_probe` 阈值未同步 | 告警刷屏、掩盖真告警 | 阶段 3 同步改 `bridge_rss_mb` |
| 评测脚本不在仓库 | 结论不可复现 | 阶段 1 先补齐 |
| int8 量化后评测数字失效 | 换了个没验证过的模型 | int8 必须重跑评测才能上线 |
| 升级实例配置时数据盘未保留 | 索引/角标全丢 | 变配前确认 `/opt/qicheng` 在数据盘；核对 `docs/internal/项目记忆.txt:1031` 的清单 |

## 10. 核验边界

- 云端规格：2026-12-18 17:29 直连 `152.136.116.58` 实测（CPU/内存/swap/磁盘/OS/Python/进程 RSS/依赖版本），**非估算**
- 向量库类型：以 `rag/kotaemon/flowsettings.py:283-289` 代码为准（Chroma 生效），**已修正 `.memsearch/memory/2026-12-16.md:71` 的误述**
- embedding 模型体积/速度/延迟：来自本仓 `embed_eval_report.md`（fp32，自测）+ 公开实测案例（int8）
- fastembed 支持模型清单、0.10.0 的 Python 版本要求：fastembed 官方文档与 PyPI（2026-12-18 核对）
- **价格**：本机无云厂商 API 工具，无法查询实时报价，也无法代下单；升配差价以控制台为准
- CPU 重算耗时的服务器折算是按 24 线程 → N 核线性折算，**实际需在目标机上以 100 段小样本实测校准**
