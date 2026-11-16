# -*- coding: utf-8 -*-
"""调度 · 由意图决定谁来回答。

规则优先（词根最长命中），规则未命中再问模型，最后落 general 兜底。
插件从 plugins/ 目录发现，config 只做兜底，加新智能体不需要改这里。
"""
import re

import qclog
from core.llm import _complete_with, _intent_model, llm_complete, llm_ready
from core.plugins import load_experts
# 制度语汇表与时效闸门共用同一张（layers/rag.py）：「这句话在问规则」的判据只有一份，
# 两处判法不一致就会出现「路由对但闸门漏」或反过来。
from layers.rag import POLICY_WORDS

LOG = qclog.get("app")

def route_agent(question, cfg, prev_agent=None, ask_round=0):
    agents = load_experts(cfg=cfg)
    # 1) 制度语汇抢占：词根最长命中会把「体育类目标专业必选哪些科目」判给特长专家
    #    （「体育」2 字先命中），而特长库是教研语料、没有官方溯源，角标链接全会落空。
    #    只要句子里出现制度语汇，这就是选科/升学规则问题，先于一切直接归 admission。
    hits = [w for w in POLICY_WORDS if w and w in question]
    if hits:
        adm = next((a for a in agents if a["id"] == "admission"), None)
        if adm:
            return adm, "rule", "制度语汇命中「%s」" % hits[0]
    # 2) 追问继承：追问是对同一话题的深入（qid 没换），上一轮路由已经判对过一次，
    #    这轮再靠表面词根重新猜，等于丢掉已知答案去赌一个新的。换新问题（ask_round=0）
    #    不受影响；追问里真问到了规则类内容，会被上面的制度语汇抢占接走。
    if ask_round > 0 and prev_agent:
        prev = next((a for a in agents if a["id"] == prev_agent), None)
        if prev:
            return prev, "inherit", "追问沿用上一轮专家「%s」（新问题会自动重新路由）" % prev["name"]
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
                    "content": (
                        "你是意图分类器。只输出 JSON，不要解释。可选值见列表，无法归类输出 general。\n"
                        # 「等级考赋分怎么算」原来被判给 learning：模型看到「怎么算」就往学习方法上靠。
                        # 判据得是「问规则还是问方法」，不是句式。
                        "边界：问制度、规则、计分、资格、时间节点 → admission；"
                        "问怎么学、怎么练、怎么提分、习惯与方法 → learning。"
                    ),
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
