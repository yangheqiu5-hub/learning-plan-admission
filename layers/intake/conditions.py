# -*- coding: utf-8 -*-
"""问诊 · 条件/资格类判定与核对清单。

追问收紧后只有两种场景会问：档案冲突、条件核对。本模块负责第二种：
1. condition_mode：这句话是不是在问条件、资格、材料、流程这类「先把标准讲全」的问题；
2. checklist_from_model：只从本次检索资料里抽家长能逐条核对的条目，抽不到就返回空。
清单不从通用常识生成——让家长对着编出来的清单核对，比不问更糟。
"""
import json
import re

import qclog
from core.llm import _complete_with, _intent_model

LOG = qclog.get("app")

COND_WORDS = ("条件", "资格", "材料", "证件", "要求", "门槛", "流程",
              "怎么入学", "入学", "报名", "需要什么", "需要哪些", "要准备")

CHECK_SYS = (
    "你是义务教育与升学政策的核对助手。给你一条家长问题和几段政策资料，"
    "请从资料里抽出家长可以逐条对照自己情况的条目。\n"
    "只输出 JSON 数组，不要任何解释，不要 Markdown 围栏：\n"
    '[{"key":"<≤8 字，用作字段名>","label":"<≤18 字，家长看得懂的一句话>"}]\n'
    "要求：\n"
    "1. 3—6 项，只取资料里明确写到的、家长手上能核对的东西，四类之一：\n"
    "   ① 证件材料（如户口簿、房产证、居住证明、预防接种证）；\n"
    "   ② 已办手续（如信息采集、登记入学报名、材料审核）；\n"
    "   ③ 硬性资格（如本区户籍、学区内房产）；\n"
    "   ④ 时间节点（如某月前完成登记）。\n"
    "2. 家长要能直接回答「已有 / 没有 / 不确定」。label 用名词短语或「已完成……」，不要写成问句。\n"
    "3. 以下都不算条目，一律不列：入学路径与政策概念（登记入学、对口直升、公民同招、多校划片、"
    "公办划片、学区房）、需要比较优劣或做选择的事、需要我们先测算的事。\n"
    "4. 资料里没写的一律不列，不要补充常识或通用清单。\n"
    "5. 资料不足 3 项时给空数组 []，宁可不问也不要凑数。"
)


def condition_mode(question, agent, cfg=None):
    """这句话是不是在问条件/资格/材料/流程。

    只对 admission / general 两个专家生效（升学政策与通用问答），
    其余专家的问题不因关键词触发核对，避免把学科问题也变成查户口。
    """
    policy = ((cfg or {}).get("intent") or {}).get("ask_policy") or {}
    agents = policy.get("condition_agents") or ["admission", "general"]
    if (agent or {}).get("id") not in agents:
        return False
    q = question or ""
    # ADR-0016：规划/路线/路径这类方案题交给 L5 新骨架（读文自查），不再触发
    # 核对表单——原 PATH_WORDS 与 L5 cues 高度重叠，会把方案题从 L5 骨架里抢走。
    return any(w in q for w in COND_WORDS)


def _json_list(text):
    """从模型输出里取第一个 JSON 数组。"""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    hit = re.search(r"\[[\s\S]*\]", cleaned)
    if not hit:
        return []
    try:
        obj = json.loads(hit.group(0))
    except Exception:
        return []
    return obj if isinstance(obj, list) else []


def checklist_from_model(question, evidence, cfg, limit=None):
    """把资料抽成 3—6 项核对条目。失败、解析为空或不足 3 项都返回 []。"""
    m = _intent_model(cfg)
    if not m or not evidence:
        return []
    cap = int(limit or (((cfg.get("condition") or {}).get("checklist_max")) or 6))
    cap = max(3, min(8, cap))
    chunks = []
    for e in (evidence or [])[:4]:
        title = str(e.get("title") or "").replace("\n", " ").strip()
        content = str(e.get("content") or "").replace("\n", " ").strip()[:600]
        chunks.append("[%s] %s｜%s" % (e.get("id"), title, content))
    user = "家长问题：%s\n\n【资料】\n%s" % (question, "\n".join(chunks))
    try:
        out = _complete_with(m, [{"role": "system", "content": CHECK_SYS},
                                 {"role": "user", "content": user}],
                             max_tokens=600, temperature=0, timeout=m.get("timeout"))
    except Exception as exc:
        LOG.warning("[P-08] 条件清单生成失败：%s：%s", type(exc).__name__, str(exc)[:120])
        return []
    items, used = [], set()
    for it in _json_list(out):
        if not isinstance(it, dict):
            continue
        key = str(it.get("key") or "").strip()
        label = str(it.get("label") or "").strip()
        if not key or not label or key in used:
            continue
        if len(key) > 12 or len(label) > 24:
            LOG.info("[P-08] 丢弃超长核对项 | key=%r label=%r", key, label[:30])
            continue
        items.append({"key": key, "label": label})
        used.add(key)
        if len(items) >= cap:
            break
    return items if len(items) >= 3 else []
