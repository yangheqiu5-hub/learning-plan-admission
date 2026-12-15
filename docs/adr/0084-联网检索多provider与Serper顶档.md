# 0084 联网检索多 provider：Serper 临时顶档（Tavily 额度用尽）

- 状态：已采纳（2026-12-15）
- 相关：ADR-0061（省份官方域）、ADR-0063（追问补主语/官方域相关性）、ADR-0075（档案省兜底）
- 改动：`core/websearch.py`、`make_example.py`、`config.example.json`

## 背景

云端联网检索用 Tavily，2026-12-15 免费额度（1000 credits/月）用尽。Tavily 每
月 1 日重置；按量 $0.008/credit。用户拍板：**本月先用 Serper.dev 顶，下月换公司
提供的 DeepSeek 搜索 API**。联网适配器此前硬编码 Tavily（`provider` 键已移除）。

调研口径：Serper.dev 一次性免费 2500 次（6 个月有效，之后 $1/1000 次）；
智谱 Web Search `search_std` 0.01 元/次且支持 `search_domain_filter`（备选）；
Brave/博查定价页未抓下来，不采用。

## 决策

1. **`web_search.provider` 键回归**：`tavily`（缺省）/ `serper`。`_fetch` 按
   provider 构造请求、解析响应，统一返回 `[{title, url, content}]`；上游
   `search()` 的两段官方域优先、tier 三档、去重、截断全部不感知厂商差异。
2. **密钥分开存**：Tavily 仍读 `api_key`，Serper 读 `serper_api_key`；切 provider
   只改一个键，不丢另一家的 key。`enabled()` 改为按**当前 provider** 取 key——
   填 serper_api_key 之前本地/云端联网处于关闭态（不是静默用错 key）。
3. **Serper 适配**：POST `https://google.serper.dev/search`，`X-API-KEY` 鉴权，
   `gl=cn`、`hl=zh-cn`（`serper_gl`/`serper_hl` 可覆盖）。Serper 没有
   `include_domains` 参数，官方域优先改用 Google `site:` 语法拼进查询词：
   `q (site:a OR site:b)`，域名表去重并截前 8 个。`organic[].link/snippet`
   映射为 `url/content`；响应缺 `organic` 按 W-02 处理。
4. 共用 `_post_json`（仍强制绕系统代理、拒绝重定向）。
5. 下月 DeepSeek 搜索 API 落地时，用同一 `provider` 分发表加一家即可。

## 后果

- 填 `serper_api_key` 前，`enabled()` 为假 → 联网不触发、答案走本地无资料路径；
  这是预期行为，不可用旧 Tavily key 冒充 Serper。
- 模板 `config.example.json`：`provider=tavily`、两把 key 均空。
- Serper 的 `snippet` 比 Tavily 的正文抽取短；`_CONTENT_CLIP` 1200 不受影响。
- 校验：单元/集成离线断言（provider 取 key、site: 拼接、字段映射、两段官方域
  优先、异常分支）+ `qc_refs.py`、`qc_llm_conf.py`、`qc_need_check.py` 全过。
