# 测试与验收脚本

项目原来平铺在根目录的 `qc_*` 脚本已按用途归到 `tests/` 下（2026-12-15）。
命令默认在**仓库根目录**执行；Windows 下把 `python` 换成 `.venv/Scripts/python.exe`。

## tests/offline/ —— 离线断言

不连服务、不调模型，失败退出码为 1（个别只打印结果的以脚本头部说明为准）。

| 脚本 | 覆盖 |
|---|---|
| `qc_refs.py` | 引用/角标、编号校正、联网解析、ADR 编号/引用一致性等离线断言 |
| `qc_occupation.py` | 职业大典字典加载、别名、卡片 |
| `qc_admin_metrics.py` / `qc_admin_search.py` | 管理台指标、搜索、CSV、坏文件容错 |
| `qc_admission_backtest.py` / `qc_admission_check.py` | 录取冲稳保回测与口径校验 |
| `qc_answer_audit.py` | 回答合规审计（红线/提醒） |
| `qc_career_chain_check.py` | 选科—专业—就业关联提醒（ADR-0086） |
| `qc_deep_plan_check.py` / `qc_detail_plan_check.py` | 详细规划链、课程地图、学段边界 |
| `qc_empty_retry.py` | 空输出重试与兜底（ADR-0044） |
| `qc_entry_split_check.py` | 双入口路由 + 通用入口多维拆分（ADR-0085） |
| `qc_grade_check.py` | 年级槽位与冲突裁决（ADR-0042/0046） |
| `qc_llm_conf.py` | 模型配置体检（thinking/额度/模板密钥） |
| `qc_opening_check.py` | 一句话答案首句与尾章格式（ADR-0076） |
| `qc_ops_check.py` | 运维口径、告警、日志清理 |
| `qc_policy_need_check.py` | 政策题分层判据 |
| `qc_web_search_check.py` | 联网主题逐条过滤与官方域收窄（ADR-0091/0089，离线桩掉网络出口） |
| `qc_route_check.py` | 模型路由双轨接线（ADR-0051） |
| `qc_tunnel_check.py` | 隧道来源判定、管理台 404/401 |
| `qc_type_flow_check.py` | 题型分流与报告链（ADR-0045/0049） |
| `qc_ui_reuse_check.py` | 重启复用已开页面（ADR-0047） |

## tests/frontend/ —— 前端 DOM 桩（Node，零依赖）

真实 `app.js` 加载进最小 DOM 桩，跑渲染/交互断言；失败退出码为 1。

| 脚本 | 覆盖 |
|---|---|
| `qc_profile_check.js` | 档案页渲染、收集与写回 |
| `qc_deep_mode_check.js` | DEEP 开关三态与急停 |
| `qc_report_gate.js` | 报告缺口三选一 |
| `qc_next_q_check.js` | 「下一步可以问」chips 切句与排序 |
| `qc_cite_check.js` | 引用角标重排与复制文本 |
| `qc_trace_check.js` | 资料溯源面板 |
| `qc_entry_check.js` | 智能体入口卡片、上下文条、弹层搜索与引导卡 |

## tests/e2e/ —— 在线联调 / 评测

需要先启动应用、检索桥接或外部模型/本地语料，结果供人工核对，**不要当 CI 断言跑**。

| 脚本 | 前置条件 |
|---|---|
| `qc_flow_check.py` / `qc_consult_len.py` / `qc_length_check.py` | 应用 + LLM |
| `qc_share_check.py` | 应用 + 检索桥接 |
| `qc_ask_check.py` / `qc_file_ab.py` / `qc_rank_diag.py` / `qc_rerank_arms.py` | 应用 + 桥接（部分需 LLM） |
| `qc_rag_mode_eval.py` | 检索桥接 |
| `qc_ab_test.py` | 应用 + LLM（旧骨架快照在 `tests/fixtures/_old_intent.json`） |
| `qc_detail_plan_golden.py` | 真实链路（可先用 `--prepare-only` 跑离线准备段） |
| `qc_llm_sample.py` / `qc_eval_corpus.py` / `qc_cluster_corpus.py` | 本地语料/评测数据 + LLM 或 kotaemon venv |
| `qc_uni_corpus.py` / `qc_uni_verify.py` | 本地院校语料/PDF 真值目录 |
| `qc_web_probe.py` | 联网 official 主题/归属线上探针（烧检索配额，需 key，含空手率闸门） |

## tests/fixtures/

测试快照与固定数据（`_old_intent.json` 等），由相关脚本读取。
