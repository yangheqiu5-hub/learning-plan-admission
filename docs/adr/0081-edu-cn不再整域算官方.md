# 0081 edu.cn 不再整域算官方（院校站退回公开资料）

- 状态：已采纳（2026-12-14 实施，2026-12-15 补 ADR）
- 相关：ADR-0058（只有官方域联网条目才挂 links）、ADR-0061/0063/0071（省域官方域与挂链闸门）

## 背景

`web_search.official_domains` 的口径是「相等或真子域即官方」，而 `tier == "official"` 是联网条目挂 links、
进「政策原文」、并用角标显示的唯一开关（ADR-0058）。`edu.cn` 是「中国教育和科研计算机网」，整域包含：

- 省级考试院（`shmeea.edu.cn` 等，多数省不在 `data/province_official.json` 之外另有域名体系）；
- 几乎所有高校站（`zsb.bnu.edu.cn`、`www.whxy.edu.cn`）；
- 高校研究中心、媒体转载（中国教育在线等）。

2026-12-08 上海题实测：4 条「官方」分别是武汉学院、西南大学研究中心、郑州大学、中国教育在线。
ADR-0071 已经把「点名省份」的定向检索与挂链按省域收口（问某省只在省域 + 国家层面搜/挂），
但**非点名省份题、以及联网兜底的非政策类问题**仍走通用官方域，院校站与媒体转载继续被标成官方，
拿到可点链接与角标。

## 决策

1. `core/websearch.py:DEFAULT_OFFICIAL` 去掉 `edu.cn`，只保留 `gov.cn` / `bjeea.cn` / `moe.gov.cn`；
   `config.json` 与 `config.example.json` 的 `web_search.official_domains` 同步为这三项（2026-12-14 已改运行时配置）。
2. 省级考试院走 `data/province_official.json`：问到该省时，省域补进分档规则（`tier_rules = official + pdom`），
   所以「上海呢」里的 `shmeea.edu.cn` 仍是官方。
3. 国家层面判定（`is_national_domain` / `NATIONAL_HOSTS`）不变：`www.gov.cn` / `moe.gov.cn`（含子域）/
   `yz.chsi.com.cn`。
4. 显式 `official_domains: []` 的语义不变（不回落默认）。

## 后果

- 院校站、研究中心、媒体转载的联网条目降为「网络来源（公开资料）」，不挂 links、不出官方角标、不参与「政策原文」。
- **覆盖 2026-12-12 批 2.8 的拍板 ⑨「院校网站算官方可以挂（edu.cn 整域官方维持现状）」**：
  以 12-14 这次为准（同日改线上 `config.json` 并同步代码），⑨ 作废。
- 需要挂院校原始信息时，走省域官方域或国家层面来源；院校站只作公开资料线索。
- 已知遗留（非本次引入）：`yz.chsi.com.cn` 在 `DEFAULT_OFFICIAL` 里没有条目，联网条目的 tier 仍是
  `unknown`（`is_national_domain` 只在挂链闸门里用），所以阳光高考结果不带 links。要放开应单独进
  `official_domains`，本 ADR 不动。
- 云端 `config.json` 若仍是四项（含 `edu.cn`），需随发布同步，否则本地与云端口径不一致。
