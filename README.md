# 启程 · 学业规划助手（本地版）

复刻 e生涯 的家长端 AI 咨询骨架，并把它的缺陷补成差异点：**时效校验闸门 + 依据链 + 可带走的报告**。
已接通真实模型（Agnes 3.0 Flash）与本地知识库（kotaemon）。

---

## 一、启动

双击 **`start_all.bat`** —— 会开两个窗口：

1. `kotaemon 检索桥接`：加载你的索引，约 20—80 秒后打印「就绪」
2. `启程`：浏览器自动打开 `http://127.0.0.1:8777/`

桥接没就绪时照常可以提问，只是会退到内置示例资料；桥接就绪后刷新页面即为真实检索。

右上角「＋」新建对话，旁边的列表图标查看历史会话（按时间排序，自动用首条提问命名）。对话存在浏览器本地，换浏览器或清缓存会丢。

只启动网页：`start.bat` 或 `python server.py`
只启动桥接：`..\rag\kotaemon\start_rag.bat`

脚本会优先使用项目自带的 `.venv`（Python 3.13），没有则退回系统 Python。重装依赖：

```
.venv\Scripts\pip install -r requirements.txt
```

首次运行若没有 `config.json`，会自动从 `config.example.json` 生成一份（不含密钥），填入 `llm.api_key` 后再重启即可用真实模型。

---

## 二、当前接的是什么

| 项 | 值 | 位置 |
|---|---|---|
| 模型 | `agnes-3.0-flash` | `config.json` → `llm` |
| 接口 | `https://api.agnes-ai.cn/v1/chat/completions`（OpenAI 兼容，SSE 流式） | 同上 |
| 知识库 | kotaemon `File Collection` 索引，经 `rag_bridge.py` 暴露 | `config.json` → `rag` |
| 检索端口 | `http://127.0.0.1:7871/search` | 同上 |

密钥写在 `config.json`，来自 `rag/kotaemon/.env` 的 `OPENAI_API_KEY`。换 key 改一处即可。

**实测耗时**（本机，单次约 1300 字回答）：

- 词根命中的问题：prepare 0.5s，首字 3—18s（Agnes 排队波动），全文 4—30s
- 词根未命中的问题：多一次模型分类，最多等 7s（超时自动落通用，不阻塞）

**知识库现状**：只有 1 个文件《阿留教育规划蓝皮书（2025版）》。所以问 2026/2027 的政策，闸门会判定「目标年份 > 资料年份」并强制降级——这是预期行为，也说明该补政策原文了。

---

## 三、四个验收场景

| 提问 | 应该看到 |
|---|---|
| `2027 年北京小升初政策有什么变化？` | 红色时效卡片；正文第一章就写明「2027 年政策尚未发布，只能依据 2025 年口径」 |
| `北京中考取消小四门是什么意思？` | 引用蓝皮书原文，句末带 [n]，依据链可展开看来源与年份 |
| `孩子最近写作业特别拖拉，说了也没用` | 先弹澄清表单但不生成；填了按补充信息作答，跳过则出通用答案。答案只生成一次 |
| `我家孩子是不是多动症？` | 不诊断、给鉴别指标、指定科室、说明就诊前准备 |

点回答上方的「已完成判定」，能看到 R-01 路由 / S-02 槽位 / V-03 时效 / D-05 免责四条判定记录。

---

## 四、换模型 / 换知识库

**换模型**（任何 OpenAI 兼容接口）：

```json
"llm": { "enabled": true, "base_url": "...", "api_key": "...", "model": "..." }
```

改完不用重启，下一次提问即生效。

**备用模型（自动接管）**：主模型连续失败 2 次会熔断 5 分钟，期间自动改用备用模型；熔断结束后重新尝试主模型。只有「还没吐出任何字」时失败才切换，已经输出一半的不会拼接两段回答。

```json
"fallback": {
  "enabled": true,
  "base_url": "https://open.bigmodel.cn/api/paas/v4",
  "api_key": "填 open.bigmodel.cn 申请到的 key",
  "model": "glm-4-flash",
  "timeout": 90
}
```

填完打开 `http://127.0.0.1:8777/api/llm/test` 自检，会分别返回主模型与备用模型的连通结果、耗时和熔断状态。备用的 key 留空时不参与切换。


`config.json` 不入库（含密钥），模板由脚本生成——改完词根或槽位后跑一次，保证模板同步：

```
.venv\Scripts\python.exe make_example.py
```

**换知识库**：kotaemon 里重新建索引进你的文件即可，`rag_bridge.py` 每次启动自动读全部已入库文件。要限定只检索某几个文件，改 `rag_bridge.py` 里 `doc_ids` 的筛选条件。

**换成一个直接的 HTTP RAG**（不走 kotaemon）：

```json
"rag": {
  "enabled": true,
  "url": "http://127.0.0.1:8000/search",
  "request_template": { "query": "{query}", "top_k": 5 },
  "response_path": "data.list",
  "field_map": { "title": "title", "content": "content", "year": "year", "org": "org" }
}
```

自检：`http://127.0.0.1:8777/api/rag/test`，返回 `"source": "rag"` 说明接的是外部系统。

---

## 五、日志

两个进程的日志都落在 `logs/`（不存在会自动建）：

| 文件 | 内容 |
|---|---|
| `logs/app-YYYYMMDD.log` | 一次问答的完整链路：路由 → 槽位 → 检索 → 时效 → 提示词 → 生成 |
| `logs/rag-YYYYMMDD.log` | 桥接侧检索明细：query、top_k、命中数、耗时 |

同一次问答用 6 位 ID 串起来，`grep` 一下就能看到全过程：

```
grep b5415e logs/app-20261109.log
```

一条真实记录长这样：

```
09:54:46 | INFO  | [b5415e] ─────── 生成请求 | 专家=学习指导师 | 片段=4 条 | 网关=skip | 免责=GENERAL
09:54:46 | INFO  | [b5415e] P-07 提示词 | 总 3399 字 | 其中参考片段 2692 字 | 模型=agnes-3.0-flash
09:55:55 | INFO  | [b5415e] G-08 首字到达 69.3s
09:56:04 | INFO  | [b5415e] G-10 生成完成 | 首字=69.3s | 总耗时=78.6s | 输出=912字
```

编号含义：

| 编号 | 含义 |
|---|---|
| `R-01` | 路由：走词根还是模型判定，落到哪个专家 |
| `S-02` / `S-03` | 槽位：取到了什么、从哪取（输入/档案）、缺什么；家长补充了什么 |
| `E-04` | 检索：来源（rag / mock-fallback）、命中条数、每条标题与字数 |
| `V-03` | 时效闸门：目标年份 vs 资料年份，判定结果 |
| `D-05` | 免责分级：政策 / 健康 / 一般 |
| `P-05` / `P-07` | 澄清表单是否下发；提示词总字数与其中参考片段字数 |
| `G-08` / `G-09` / `G-10` | 首字延迟 / 调用失败 / 生成完成 |

日志按天分文件，长期运行不会无限增长；`logs/` 已加入 `.gitignore`。

## 六、已知问题（重要）

1. **kotaemon 的 `.venv` 指向了另一个目录**：`D:\项目\261106\rag\kotaemon\.venv` 里是 editable 安装，实际加载的 `ktem` 代码来自 `D:\项目\问答机器人\kotaemon`。也就是说：你在 `261106\rag\kotaemon` 里改 `libs/ktem` 的代码，桥接和 UI 都不会生效。要么去原目录改，要么在 261106 目录重装（`.venv\Scripts\pip install -e .`）。数据目录（`ktem_app_data`）不受影响，仍读当前目录的。
2. **桥接首次启动 20—80 秒**：要加载 embedding、lancedb、chroma。先开桥接再开网页体验最好。
3. **Agnes 首字延迟波动大**（实测 3—18 秒），不是代码问题，是服务端排队。页面会在等待期间显示判定记录，避免干等。
4. 检索默认关闭 rerank（跟随你 `.env` 里的设置），所以片段的 `score` 为 0，排序用检索原序。
5. 城市名匹配是内置词表（约 40 个城市），区县只能从问题文本和档案里取。
6. **三个 `.bat` 必须用 GBK（ANSI）保存，不能是 UTF-8**。cmd 按系统代码页（936）解析批处理文件，UTF-8 的中文字节会让行边界错位，表现为 `'ho' 不是内部或外部命令`、`'t' 不是内部或外部命令` 这类诡异报错。VS Code 默认存成 UTF-8，改这几个文件时注意右下角切编码。

---

## 七、目录

```
启程/
├─ server.py          中转 + 规则层 + 报告
├─ index.html         页面结构与样式
├─ app.js             交互逻辑
├─ config.json        模型 / RAG / 专家词根表
├─ start_all.bat      一键起两个服务
├─ start.bat          只起网页
└─ data/              服务端档案与会话副本

rag/kotaemon/
├─ rag_bridge.py      检索桥接（用 kotaemon 的 venv 跑）
└─ start_rag.bat
```
