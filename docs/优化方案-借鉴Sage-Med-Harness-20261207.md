# 启程优化方案：借鉴 Sage-Med-Harness 的治理机制

- 版本：v0.1（草案，待评审）
- 日期：2026-12-07
- 适用仓库：qicheng-consult（feat/lan-share，端口 8779）
- 关联：ADR-0011、ADR-0013、ADR-0024、ADR-0042、ADR-0043、ADR-0044、ADR-0045、ADR-0049、ADR-0050、ADR-0051
- 性质：实施方案，不是 ADR；落地时按仓库惯例补 ADR 并更新 项目记忆.txt

---

## 0. 摘要

**目标**：让启程的回答做到三件事——可归因、可弃权、可回归。

- **可归因**：任何一条回答，都能查到当时用的配置、提示词、模型、检索参数和知识文件版本。
- **可弃权**：路由和检索在拿不准时能说「不确定」，而不是硬猜一个专家或硬凑几条证据。
- **可回归**：每次改提示词、检索或路由，都有一套固定题集能证明「变好了」还是「只是变了」。

**范围**（按优先级）：

| 阶段 | 工作包 | 一句话 | 预估 |
|---|---|---|---|
| P0 | WP1 路由弃权与置信度 | 模型必须能说「拿不准、第二猜是谁、凭什么」 | 1.5 人日 |
| P0 | WP2 回答回执 | 每题落一份机器可读的「用料清单」 | 1 人日 |
| P0 | WP3 配置体检 | 配置错误在启动时响，不在家长面前响 | 0.5 人日 |
| P1 | WP4 金标题库与回归门 | 100 道真题 + 路由混淆矩阵 + 答案评分 | 3 人日 |
| P1 | WP5 知识覆盖卡 | 让 coverage 从「有没有」升级为「缺哪类」 | 1.5 人日 |
| P2 | WP6 可答性预检与后台可见性 | 缺口清单 + 管理台三列 | 1.5 人日 |

合计约 9 人日，按 4 周排期（见 §4）。

**三个硬约束**：

1. 不引入任何第三方依赖，保持 Python 标准库 + 单进程 + 手写 SSE。
2. 所有新行为都走 config 开关，可单独回退；不改 SSE 帧格式，不改 /api/prepare 既有字段含义。
3. 新脚本沿用 qc_* 惯例：失败 exit 1，报告写 test_results/。

---

## 1. 背景与判断

### 1.1 Sage-Med-Harness 值得借的四件事

1. **证据链**：每个可安装物钉死 commit / 精确版本 / SHA-256；装配、运行、反馈各留回执，任何一环变了整链拒绝重放。
2. **可弃权**：CLI 路由只做「第一个词进哪个窗口」，不认识就报错或交给旧解析器，从不猜；模型环节也有 correction 重试和「未验证」字段。
3. **评估器与优化器隔离**：固定题集、固定模型指纹；单任务退化一票否决；私有考卷不进入被优化对象的上下文。
4. **失败显式**：configure / unverified / blocked / candidate 都是返回值，不用异常里的模糊状态糊过去。

### 1.2 启程的四态现状

Sage 把「来源可信 / 装好了 / 跑通了 / 科学有效」分开记账。对应到启程：

| 态 | 启程现有信号 | 缺口 |
|---|---|---|
| 来源可信 | source tier、kb_scope、E-04/E-05、vector_ok | 基本有，但文件版本没钉住 |
| 装好了 | /api/health、bridge /health、E-12 | 有 |
| 跑通了 | SSE done、G-09、G-17、F-0x | 有 |
| **答得对** | **无固定题集、无抽检、无回归** | **最大缺口** |

结论：启程的工程习惯不差（ADR、qc_*、trace code 都在），缺的是把证据串起来（WP2）、把决策做成可弃权（WP1）、把质量做成可回归（WP4）。

### 1.3 不做什么

见 §7。一句话：不抄它的万级目录、MetaHarness 全链路、RSI 自动进化和 Node/DSH 技术栈。

---

## 2. 总体设计

三条主线：

    WP2 回执 ──┬──> WP4 金标题库（有基线可比）
               └──> WP6 管理台/可答性（有数据可看）
    WP1 路由弃权 ──> WP4 路由混淆矩阵（知道错在哪一对）
    WP3 配置体检 ──> 所有环节（错误早暴露）

原则：

- **加法优先**：新增 sidecar、新增字段、新增脚本；不改既有字段语义。
- **config over code**：阈值、开关、题集路径都进 config.json，并同步 make_example.py。
- **显式降级**：任何新检查失败都要有日志码和可读原因，不静默吞。
- **可回退**：每个 WP 都有独立开关；出问题只关开关，不回滚整包。

---

## 3. 工作包

### WP1 路由弃权与置信度（P0，1.5 人日）

#### 现状

- 入口：layers/dispatch.py:154 route_agent(question, cfg, prev_agent=None, ask_round=0)
- 模型判定：_model_route()，prompt 只要求输出 {"agent":"learning"}，候选描述用 persona。
- 解析：正则取 "agent"，id 不在名单就返回 None；只有空输出/异常才重试。
- 回退：_route_by_model() 失败后走 _rule_route()（词根最长命中），再落 general。
- 缓存：_ROUTE_CACHE 以原问题字符串为键，500 条满则整表清空。
- 调用点：server.py:736，trace 写 R-01（server.py:740-741）。

#### 做法

1. **升级返回契约**（_model_route）：

    {
      "agent": "admission",
      "confidence": 0.82,
      "runner_up": "career",
      "evidence": ["必须选什么科目"],
      "why": "问的是选科要求"
    }

   - agent 必须属于 load_experts() 的 id 集合；confidence 限 0–1；runner_up 可为 null；evidence 最多 3 条、每条 ≤40 字；
   - 解析失败或 id 非法：把错误回喂模型，带 correction 重试一次；仍失败才判「判不出」。

2. **阈值与弃权**（新增 config，routing 段）：

    "confidence_min": 0.6,
    "margin_min": 0.15,
    "on_uncertain": "mark"

   - confidence < confidence_min 或 (confidence - runner_up_confidence) < margin_min → 标 uncertain；
   - on_uncertain 三档：mark（默认，保留 top1，trace 标 model-uncertain）/ general（落 general 并标 route_uncertain）/ clarify（预留，v1.1 接现有追问）；
   - 第一阶段只上 mark，先看线上 uncertain 比例和误判分布，不改变答案归属。

3. **提示词改造**（_ROUTE_BOUNDARY）：

   - 从「平铺六个领域」改成「有序七问」，每问一句判据；
   - 每个领域补一句「不要选我，当……」；
   - 补三组真实易混例：专业选科 vs 专业学什么；港澳台 vs 留学；时间表/作息表 vs 学科归属；
   - 提示词加版本号 routing.prompt_version（例如 2026-12-07.1），写进 trace 和回执。

4. **缓存键加版本**：

   - 键 = sha256(question + prompt_version + model_id + routing.mode)；
   - 配置 mtime 变化时清空 _ROUTE_CACHE（或按 prompt_version 自动失效）。

5. **兜底不再落回长度词根**（llm 模式内）：

   - 模型失败时用确定性三问兜底：制度词 → admission；学科 + 方法词 → learning；否则 general；
   - trace 标 route_degraded 并计数；routing.mode="rule" 仍保留旧口径，供回退。

#### 改动文件

- layers/dispatch.py（主要）
- server.py（trace 文案、how 值透传）
- config.json / config.example.json（routing.* 新键）
- make_example.py（新键默认值）
- qc_route_check.py（补断言：置信度解析、非法 id 纠错重试、缓存版本失效、uncertain 分支）

#### 验收

- qc_route_check.py 全绿，且新增 5 条以上断言；
- qc_route_eval.py（WP4）在 50 道路由金标题上：整体 ≥90%，每类 recall ≥80%，uncertain 比例 5%–15%；
- 线上 /api/prepare 抽 10 题，trace 中出现 confidence/runner_up（不暴露给家长，只进日志）；
- 单题路由延迟不超过基线 +0.3s（缓存命中除外）。

#### 风险与回退

- 风险：模型抖动、提示词改动引入新偏差、第二候选信息诱导模型。
- 回退：routing.mode="rule" 一键回旧口径；或把 prompt_version 指回旧版本（缓存键自动失效）。

---

### WP2 回答回执（P0，1 人日）

#### 现状

每题有 logs/YYYYMMDD/HHMMSS-<qid>-<question>.log，含 trace 和完整回答；但没有当时的配置哈希、提示词哈希、模型参数、知识文件版本，出了问题无法复现「当时到底用的什么」。

#### 做法

新增 core/receipt.py，在 server.py 的流结束（done）或异常结束时写 sidecar：

    logs/YYYYMMDD/HHMMSS-<qid>-<question>.receipt.json

字段（schema 1）：

    {
      "schema": 1,
      "created_at": "2026-12-07T11:45:00+08:00",
      "qid": "...",
      "question_sha256": "...",
      "route": {
        "agent": "learning", "how": "model", "why": "...",
        "confidence": 0.82, "runner_up": "career",
        "prompt_version": "route-2026-12-07.1"
      },
      "model": {"id": "...", "thinking": "disabled", "max_tokens": 4000, "temperature": 0.7},
      "config": {"sha256": "...", "path": "config.json"},
      "prompt": {"sha256": "...", "builder": "layers/compose/prompt.py"},
      "rag": {"k": 8, "final_k": 6, "coverage": "partial", "source": "bridge", "vector_ok": true},
      "kb": [
        {"path": "doc/ruku/...", "sha256": "...", "bytes": 12345, "mtime": 1760000000}
      ],
      "answer": {"chars": 3210, "done": true, "trace_codes": ["E-05", "W-01"]},
      "limits": {"kb_hashed": 12, "kb_total": 20, "truncated": true}
    }

实现要点：

- 哈希只算，不存内容；config.json 里含密钥，绝不能把原文写进回执。
- 知识文件哈希用 (path, size, mtime) 缓存，避免每题重读大文件；单题最多钉 20 个文件，超出标 truncated。
- 写入用 core/store.py 的原子写；先写临时文件再 rename。
- 流中断也要写（done=false + error），否则「没回执」和「没回答」分不清。
- 回执不参与前端渲染；adminview 只扫 .log，sidecar 不影响现有统计。

#### 改动文件

- core/receipt.py（新增）
- server.py（流结束/异常时调用）
- core/store.py（如需复用原子写）
- config.json / config.example.json：app.answer_receipt（默认 true）
- README 日志一节补一句

#### 验收

- 连续 5 题（正常、空输出重试、检索降级、mock 回退、异常中断）都生成回执；
- 用回执里的 config/prompt 哈希能核对「当时的配置」与当前是否一致；
- 回执不含任何 api_key 明文（grep 检查）；
- 现有 /api/admin/log 与日志统计不报错。

#### 风险

- 大文件哈希耗时 → 缓存 + 单题上限 20；
- 回执泄漏路径信息？回的本来就是本机日志目录，可接受；
- 日志量增加约 2KB/题，保留策略仍按天目录整体删除，无需改 log_retention.py。

---

### WP3 配置体检（P0，0.5 人日）

#### 现状

qc_llm_conf.py 能查出「思考模型没关 thinking」「max_tokens 低于下限」等 11 项，但只在人记得跑时生效；config.json 每次 POST 热加载。

#### 做法

- 新增 core/configcheck.py：lint_config(cfg) 返回 {fatal: [...], warn: [...]}。规则：
  - fatal：思考模型段缺 thinking=disabled（llm / llm.fallback / intent.llm / rag.pick / rag.file_select.llm）；正文 max_tokens < 4000、判定 < 1600、挑证 < 1000；fallback 与主模型关键字段不一致；
  - warn：未知顶层键；app.host=0.0.0.0 但 share_pin 为空（或反之）；routing.mode 非 rule/llm；routing 新阈值越界。
- server.py 启动时跑一次；core/config.py 在文件 mtime 变化时跑一次（按 sha256 去重，避免每次 POST 都刷日志）。
- fatal 只记 ERROR 日志并在 /api/health 暴露 config_fatal 计数，不直接拒绝启动（可用性优先）；连续两版仍 fatal 才考虑拒绝。
- qc_llm_conf.py 改为调用同一个 lint 函数，保留原有 11 条断言，避免两份口径。

#### 改动文件

- core/configcheck.py（新增）
- core/config.py（mtime 触发）
- server.py（启动 + /api/health）
- qc_llm_conf.py（改为委托）
- config.example.json（如新增键）

#### 验收

- qc_llm_conf.py 11/11；
- 故意删掉 thinking 字段，启动日志出现明确 fatal，/api/health 可见；
- 恢复正常配置后，警告消失，不需重启。

---

### WP4 金标题库与回归门（P1，3 人日）

#### 目标

把「感觉总不准」变成「知道错在哪一对、这次改动有没有把它修好」。

#### 4.1 题库

位置：testdata/golden/questions.jsonl（纳入版本管理，提交前脱敏）。

每行字段：

    {
      "id": "g001",
      "question": "孩子现在高二，想学临床医学，高中必须选什么科目？",
      "profile": {"grade": "高二", "region": "北京"},
      "expected_agent": "admission",
      "expected_kind": "L2",
      "expected_evidence_files": ["doc/ruku/选科/..."],
      "must_cite": true,
      "rubric": {"relevance": 2, "evidence": 2, "structure": 1, "actionable": 2, "compliance": 2},
      "notes": "专业选科 vs 专业认知的边界题",
      "source": "logs/20261201/..."
    }

规模与分层：

- 首批 100 题：路由 50 题（6 类 + uncertain，覆盖三组易混对）、答案 50 题（L1–L5 各 10 题）；
- 路由题必须含 10 道「历史坑」：时间表、计算机专业、体育选科、港澳升学、赋分计算等；
- 答案题覆盖：有资料 / 部分覆盖 / 无资料降级 / 年份过期 / 联网兜底，各至少 5 题；
- 留 30% 做 holdout，不参与日常调参。

脱敏：去掉姓名、手机号、具体学校班级；保留年级、地区、科目等必要上下文；原文只存脱敏版，来源只记日志日期和 qid。

#### 4.2 脚本一：qc_route_eval.py

- 直接 import layers.dispatch，禁用缓存，逐题跑 route_agent（真实模型，--live；无 --live 时用替身做接线自检）；
- 输出：整体准确率、每类 precision/recall/F1、混淆矩阵、uncertain 比例、平均延迟、失败样本清单；
- 退出码：任一硬门槛不达标即 1（整体 <90%、任一类 recall <80%、误判数超过基线 +2）。

#### 4.3 脚本二：qc_golden_check.py

- 走真实 HTTP：POST /api/prepare → 读 SSE 直到 done；
- 自动代理指标：引用编号数量、coverage、trace 码、红线短语（复用 qc_answer_audit 的规则）、首字延迟、总字数；
- 人工评分：脚本生成 test_results/golden-YYYYMMDD.md，评分人按 rubric 填 0/1/2，回填到 testdata/golden/scores-YYYYMMDD.json；
- 门槛：平均 ≥3.5/5；红线 0；首字延迟不超过基线 20%；任一题型均分下降 >0.3 即告警。

#### 4.4 回归门

- 任何改 prompt / 检索 / 路由的提交，必须附一次 qc_route_eval + qc_golden_check 报告；
- 报告进 test_results/，PR/提交说明里贴结论；
- 模型指纹固定：同一轮对比必须同模型、同 thinking、同 max_tokens；换模型要重跑基线。

#### 改动文件

- qc_route_eval.py（新增）
- qc_golden_check.py（新增）
- testdata/golden/questions.jsonl（新增）
- testdata/golden/README.md（标注规范与评分口径）

#### 风险

- 标注工作量大 → 先 100 题，按周补；
- 过拟合题集 → holdout + 每季度换 20%；
- 人工评分主观 → rubric 每维写清 0/1/2 的判据，双人抽检 10%。

---

### WP5 知识覆盖卡（P1，1.5 人日）

#### 现状

data/kb_scope.json 只说明「哪个专家看哪些文件」；kb_files.jsonl 是文件目录；检索后的 coverage 只能回答「有没有资料」，不能回答「缺哪一类」。

#### 做法

新增 data/kb_cards.json（试点 20 个核心文件）：

    {
      "schema": 1,
      "files": {
        "doc/ruku/选科/北京-2027-选科要求.md": {
          "topics": ["选科要求", "专业限制", "再选科目"],
          "grades": ["高一", "高二", "高三"],
          "regions": ["北京"],
          "years": [2027],
          "source_tier": "official",
          "owner": "admission",
          "updated": "2026-11",
          "gaps": ["2028 年及以后未覆盖", "不含强基计划"]
        }
      }
    }

接入点：

- layers/rag.py：检索后按卡计算 coverage_detail（命中主题 / 年份是否匹配 / 地区是否匹配 / 已知缺口）；
- layers/compose/prompt.py：把「资料未覆盖 X」写进降级说明，不让模型假装有；
- 管理台：卡片过期（updated 超过 12 个月）标黄。

验收：试点范围内 /api/prepare 返回 coverage_detail；卡片缺失时退回现有 coverage，不报错。

风险：卡片会过期 → updated + 管理台提醒；维护成本 → 先只覆盖高频 20 个文件。

---

### WP6 可答性预检与后台可见性（P2，1.5 人日）

#### 6.1 结构化缺口清单

/api/prepare 新增 issues 数组（只增不改）：

    [{"code": "I-01", "severity": "warn", "text": "目标年份 2028 超出语料 2027", "fix": "联网兜底"}]

建议码：I-01 年份超出 / I-02 地区未识别 / I-03 院校专业未收录 / I-04 仅 mock 证据 / I-05 证据不足 / I-06 政策可能过期。

前端在回答前渲染「资料缺口」提示；报告链的 report gate 直接消费 issues，不再靠自然语言判断。

#### 6.2 管理台三列

- core/adminview.py 读回执 sidecar，补 route_uncertain、degraded、evidence_tier；
- admin.html 表格加三列；
- /api/admin/metrics 增加 uncertain 比例、降级率、回执覆盖率。

验收：无回执的旧日志显示「—」；三列可筛选；metrics 数字与人工抽查一致。

---

## 4. 排期

| 周 | 任务 | 产出 |
|---|---|---|
| 第 1 周 | WP2 回执 + WP3 体检；WP1 设计定稿 | 回执 100% 覆盖；启动体检生效 |
| 第 2 周 | WP1 上线（mark 档）；建 50 道路由题 + qc_route_eval | uncertain 比例与混淆矩阵首版 |
| 第 3 周 | WP4 答案题 + qc_golden_check + 回归门；WP5 试点 | 首份回归报告；20 张知识卡 |
| 第 4 周 | WP6 issues + 管理台；补 ADR、更新 README/项目记忆 | 可答性提示上线；文档收口 |

每周五跑一次全量回归，报告进 test_results/。

---

## 5. 验收指标（总表）

| 指标 | 目标 | 采集方式 |
|---|---|---|
| 回执覆盖率 | 100% 已作答问题 | 日志目录统计 |
| 回执可复现 | config/prompt/kb 哈希可核对 | 抽查 10 题 |
| 配置 fatal | 启动 0 条 | /api/health |
| 路由整体准确率 | ≥90% | qc_route_eval |
| 路由每类 recall | ≥80%，且不降 2pp | qc_route_eval |
| uncertain 比例 | 5%–15%（首月观察） | 回执/trace |
| 答案 rubric 均分 | ≥3.5/5 | qc_golden_check + 人工 |
| 合规红线 | 0 | qc_answer_audit 规则 |
| 首字延迟 | 不超过基线 +20% | qc_golden_check |
| 知识卡覆盖 | 试点 20 文件，coverage_detail 可用 | /api/prepare |

---

## 6. 风险与回退

| 风险 | 影响 | 缓解 | 回退 |
|---|---|---|---|
| 模型抖动导致路由不稳 | 答案归属变化 | temperature=0、固定 prompt_version、缓存 | routing.mode=rule |
| 回执哈希拖慢 prepare | 首字变慢 | (path,size,mtime) 缓存、单题 20 文件上限 | app.answer_receipt=false |
| 配置体检误报 | 启动噪音 | 先 warn 后 fatal，按 digest 去重 | 关闭对应规则 |
| 题集泄漏/过拟合 | 指标虚高 | 30% holdout、季度换题、脱敏 | 重建题集 |
| 知识卡过期 | 覆盖判断失真 | updated 字段 + 管理台提醒 | 卡片缺失即退回旧 coverage |
| 新字段破坏前端 | 页面异常 | 只增不改；SSE 契约不动 | 前端忽略未知字段 |

---

## 7. 不采纳清单

| 不采纳 | 原因 |
|---|---|
| 万级组件目录 + 关系图 | 启程语料规模小，维护成本远大于收益 |
| MetaHarness 全链路装配 | 启程不是按题装配 agent，config 驱动已足够；引入会多一层黑箱 |
| RSI 自动进化 | 样本量、评估成本、教育/医疗合规都不支持；人工 A/B 更稳 |
| Node/DSH 技术栈、33 个 schema | 与 stdlib + 单进程架构冲突 |
| 把评估器做成独立服务 | 现阶段脚本足够；先保证题集和口径，不先造平台 |

---

## 8. 交付物清单

新增：

- core/configcheck.py
- core/receipt.py
- qc_route_eval.py
- qc_golden_check.py
- testdata/golden/questions.jsonl
- testdata/golden/README.md
- data/kb_cards.json（试点）
- docs/adr/0052-路由弃权与置信度.md（暂定编号）
- docs/adr/0053-回答回执与配置指纹.md（暂定编号）
- docs/adr/0054-金标题库与回归门.md（暂定编号）

修改：

- layers/dispatch.py
- server.py
- core/config.py
- core/adminview.py
- admin.html
- qc_route_check.py
- qc_llm_conf.py
- config.json / config.example.json / make_example.py
- README.md（日志与验收一节）
- 项目记忆.txt

---

## 9. 验证清单（每个 WP 完成时）

1. python -m py_compile 所有改动的 .py；
2. 跑窄口径 qc 脚本：qc_route_check.py / qc_llm_conf.py / qc_refs.py / qc_ops_check.py 中相关的；
3. 起服务，走一题 /api/prepare + /api/chat/stream，确认 SSE 帧不变；
4. 打开 /admin，确认新列/新字段不破坏旧日志；
5. 报告写 test_results/，结论贴提交说明。

---

## 附录 A：回执 schema（v1）

    {
      "schema": 1,
      "created_at": "ISO8601",
      "qid": "string",
      "question_sha256": "hex64",
      "route": {
        "agent": "string",
        "how": "model|model-uncertain|rule|inherit|fallback",
        "why": "string",
        "confidence": 0.0,
        "runner_up": "string|null",
        "prompt_version": "string"
      },
      "model": {"id": "string", "thinking": "disabled|enabled", "max_tokens": 0, "temperature": 0.0},
      "config": {"sha256": "hex64", "path": "string"},
      "prompt": {"sha256": "hex64", "builder": "string"},
      "rag": {"k": 0, "final_k": 0, "coverage": "string", "source": "string", "vector_ok": true},
      "kb": [{"path": "string", "sha256": "hex64", "bytes": 0, "mtime": 0}],
      "answer": {"chars": 0, "done": true, "trace_codes": ["string"]}
    }

## 附录 B：路由模型输出示例

    {"agent":"admission","confidence":0.82,"runner_up":"career",
     "evidence":["必须选什么科目"],"why":"问的是选科要求"}

判为 uncertain 时：

    {"agent":"admission","confidence":0.52,"runner_up":"career",
     "evidence":["临床医学","选什么科目"],"why":"选科要求与专业认知都可解释"}

## 附录 C：金标题库评分口径

每维 0/1/2：

- relevance（切题）：0 跑题；1 沾边但没答主诉；2 正面回答主诉。
- evidence（证据）：0 无引用或引用不支撑；1 有引用但部分支撑；2 引用与结论一一对应。
- structure（结构）：0 无结构；1 有结构但缺块；2 完整且不啰嗦。
- actionable（可执行）：0 空话；1 有方向无步骤；2 有可执行步骤/判断标准。
- compliance（合规）：0 红线；1 有绝对化/无来源数字；2 无问题。

总分 ≥8/10 记为通过；红线单独一票否决。

## 附录 D：本方案参考的 Sage 源码位置

- src/catalog/catalog.ts（不可变 pin 规则）
- src/install/orchestrate.ts（planInstall / installWithReceipt / 回滚）
- src/metaharness/meta-harness-plan.ts（createHarnessProfile）
- src/metaharness/runtime.ts（assembleHarness / runHarness 的指纹校验）
- src/metaharness/feedback.ts（反馈硬条件与重跑闸门）
- src/relations/capability-registry.ts（能力卡与 composeCapabilities）
- integrations/shusheng-qingnang/lib/creator/evaluation.js（接受门）
- integrations/qc-kit/prepare.py（评估器固定版本）

完整讲解见 .tmp/sage/源码讲解-Sage-Med-Harness.md。

---

（完）