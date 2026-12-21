# -*- coding: utf-8 -*-
"""通用入口复合问题拆分判定（ADR-0085）。

只在「没选入口（通用入口）+ 直答新题 + 非详细规划 + 非 DEEP」时调用一次模型：
判断家长这句话是否同时问了两个不同领域（学科规划 learning / 高中选科 admission /
升学政策 policy）的独立问题。

是 → 返回 2 个子问题（每个带领域标签与改写后的完整问句，保留原句上下文）；
否 / 无法判断 / 调用失败 / 格式异常 → 返回 []，调用方回落现有单专家路由链路，
不阻塞主流程。

领域集合来自 config app.entries（当前开放 admission、learning、policy）；拆出超过
max_subs 或含未开放领域一律判无效（安全侧：宁可不拆，不可拆错）。
"""
import json
import re

import qclog
from core.llm import _complete_with, _intent_model

LOG = qclog.get("app")

_SPLIT_SYSTEM = """你是学业规划助手的问题拆分器。只输出 JSON，不要解释，不要输出别的字。

本项目当前开放三个领域：
- learning（学科规划）：学习方法、作业习惯、专注力、某学科怎么学 / 怎么提分 / 学科时间安排
- admission（高中选科）：选科组合、选科要求、等级赋分、高考志愿、专业选科要求
- policy（升学政策）：幼升小、小升初、中考中招的入学政策、报名资格与材料、学区划片 / 摇号派位、转学学籍、非京籍 / 集体户等身份审核

判断家长这句话是不是同时问了「两个或以上不同领域」的独立问题（例如既问某学科怎么学、又问怎么选科，或既问入学政策、又问学科规划）。
规则：
1. 只有一个领域（哪怕同一领域里问了好几门学科或多件事，如「数学和语文怎么学」）→ 不拆，输出 {"split": false}。
2. 同时含两个或以上不同领域的独立诉求 → 拆成多个子问题：
   - agent 只能是 "learning"、"admission" 或 "policy"，且各子问题的 agent 必须不同；
   - query 改写成独立、完整、保留原句上下文（年级 / 省份 / 孩子情况）的问句，不要把另一领域的诉求混进来；
   - 幼小初升学政策（幼升小 / 小升初 / 中考中招、入学报名、学区划片）一律归 "policy"，不要归 "admission"；
   - 不得新增原问题没有的内容。
3. 拿不准是否跨领域 → 不拆（{"split": false}）。
输出格式（不要 markdown 代码块）：
拆：{"split": true, "subs": [{"agent": "learning", "query": "..."}, {"agent": "admission", "query": "..."}]}
不拆：{"split": false}
"""


def _open_entry_ids(cfg):
    """当前开放入口的专家 id（按 app.entries 顺序）；不足两个则无法拆分。"""
    raw = (cfg.get("app") or {}).get("entries") or {}
    if not isinstance(raw, dict):
        return []
    return [str(k).strip() for k in raw.keys() if str(k).strip()]


def _parse(out):
    """从模型输出里抽 JSON；乱码/截断/非对象一律 None。"""
    txt = str(out or "").strip()
    if not txt:
        return None
    m = re.search(r"\{[\s\S]*\}", txt)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _split_cfg(cfg):
    sp = (cfg.get("intent") or {}).get("split") or {}
    return sp if isinstance(sp, dict) else {}


def split_question(question, cfg, rid="-"):
    """判维度并返回 [{agent, query}, ...]（2 路，agent 互异）或 []。

    失败/判不出一律返回 []，由调用方走现有单专家路由。纯只读。
    """
    sp = _split_cfg(cfg)
    if not sp.get("enabled"):
        return []
    q = str(question or "").strip()
    if not q:
        return []
    open_ids = _open_entry_ids(cfg)
    if len(open_ids) < 2:
        return []
    max_subs = max(2, min(4, int(sp.get("max_subs") or 2)))
    timeout = max(3, int(sp.get("timeout") or 25))
    m2 = _intent_model(cfg)
    msgs = [
        {"role": "system", "content": _SPLIT_SYSTEM},
        {"role": "user", "content": "可选领域：%s\n\n用户问题：%s" % ("、".join(open_ids), q)},
    ]
    out = None
    retries = 1
    for attempt in range(1 + retries):
        try:
            out = _complete_with(m2, msgs, max_tokens=500, temperature=0, timeout=timeout)
            if (out or "").strip():
                break
        except Exception as exc:
            out = None
            LOG.warning("[%s] D-01 拆分判定第 %d 次模型调用失败：%s",
                        rid, attempt + 1, str(exc)[:120])
    obj = _parse(out)
    if not obj:
        if out is not None:
            LOG.info("[%s] D-01 拆分判定返回非 JSON，按不拆分处理", rid)
        return []
    if not obj.get("split"):
        LOG.info("[%s] D-01 拆分判定：单领域，不拆分", rid)
        return []

    raw = obj.get("subs")
    if not isinstance(raw, list):
        LOG.info("[%s] D-01 拆分判定：split=true 但缺 subs，按不拆分处理", rid)
        return []
    subs, seen = [], set()
    for it in raw:
        if len(subs) >= max_subs or not isinstance(it, dict):
            break
        aid = str(it.get("agent") or "").strip().lower()
        sub_q = str(it.get("query") or "").strip()
        if aid not in open_ids or aid in seen or not sub_q:
            continue
        seen.add(aid)
        subs.append({"agent": aid, "query": sub_q[:400]})
    if len(subs) < 2:
        LOG.info("[%s] D-01 拆分判定：子问题不足 2 个有效领域，按不拆分处理", rid)
        return []
    LOG.info("[%s] D-01 维度拆分 | 共 %d 路 | %s", rid, len(subs),
             "；".join("%s←%s" % (s["agent"], s["query"][:24]) for s in subs))
    return subs
