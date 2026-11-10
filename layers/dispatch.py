# -*- coding: utf-8 -*-
"""调度 · 由意图决定谁来回答。

规则优先（词根最长命中），规则未命中再问模型，最后落 general 兜底。
插件从 plugins/ 目录发现，config 只做兜底，加新智能体不需要改这里。
"""
import re

import qclog
from core.llm import _complete_with, _intent_model, llm_complete, llm_ready
from core.plugins import load_experts

LOG = qclog.get("app")

def route_agent(question, cfg):
    agents = load_experts(cfg=cfg)
    best_agent, best_kw, best_len = None, None, 0
    for a in agents:
        for kw in a.get("keywords", []):
            if kw and kw in question and len(kw) > best_len:
                best_agent, best_kw, best_len = a, kw, len(kw)
    if best_agent:
        return best_agent, "rule", "词根命中「%s」" % best_kw

    if llm_ready(cfg):
        try:
            catalog = "\n".join(
                "- %s：%s" % (a["id"], a["persona"]) for a in agents if a["id"] != "general"
            )
            msgs = [
                {
                    "role": "system",
                    "content": "你是意图分类器。只输出 JSON，不要解释。可选值见列表，无法归类输出 general。",
                },
                {
                    "role": "user",
                    "content": "可选领域：\n%s\n\n用户问题：%s\n\n输出格式：{\"agent\":\"learning\"}" % (catalog, question),
                },
            ]
            # 调度也走 deepseek（glm-4-flash 只留给 RAG）。只在词根未命中时才走到这里，
            # 慢一点没关系；原来给 glm 的 4s 超时对 deepseek 必挂，给足 25s 并重试一次。
            m2 = _intent_model(cfg)
            out = None
            if m2:
                for attempt in range(1 + m2.get("retries", 1)):
                    try:
                        out = _complete_with(m2, msgs, max_tokens=40, temperature=0, timeout=25)
                        if (out or "").strip():
                            break
                    except Exception as exc:
                        out = None
                        LOG.warning("[R-01] 路由第 %d 次模型调用失败：%s", attempt + 1, str(exc)[:100])
            else:
                out = llm_complete(cfg, msgs, max_tokens=40, temperature=0, timeout=25)
            m = re.search(r'"agent"\s*:\s*"([a-z_]+)"', out or "")
            if m:
                for a in agents:
                    if a["id"] == m.group(1):
                        return a, "model", "词根未命中，模型判定为「%s」" % a["name"]
        except Exception as exc:
            if type(exc).__name__ in ("timeout", "TimeoutError", "URLError"):
                detail = "模型判定超时，落通用兜底（问题越具体越快）"
            else:
                detail = "模型判定失败（%s），落通用兜底" % type(exc).__name__
        else:
            detail = "词根未命中，模型未给出有效分类，落通用兜底"
    else:
        detail = "词根未命中，未接入模型，落通用兜底"
    general = [a for a in agents if a["id"] == "general"][0]
    return general, "fallback", detail
