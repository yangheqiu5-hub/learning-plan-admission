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

# 制度词抢占的让路段（lan-share 05）：科名=语数外（必考科目，不参与选考），
# 行为词=学习规划语境。两者同在时制度词（高考/学考等）多为背景时间轴而非主诉。
_GATE_SUBJECTS = ("语文", "数学", "英语", "外语")
_GATE_ACTIONS = ("学习", "成绩", "复习", "预习", "练习", "刷题", "补习", "安排", "规划",
                "提分", "打底", "积累", "启蒙", "磨耳朵")

# 点名院校/专业抢占（2026-11-26 在线验收）：题「北京工业大学计算机专业」被 learning
# 的「计算」2 字抢走，走问诊官只问不答，联网补的 4 条官方也没用上。规则：
# 句子里有院校全名或「××专业」，且带选考/招生类口径 → 归 admission；
# 纯学习语境（怎么学/怎么练/学习方法）不抢，避免「XX专业怎么学」被误转。
_ENTITY_SCHOOL = re.compile(r"[\u4e00-\u9fa5]{2,8}(?:大学|学院|中学|小学|高级中学|职业技术学院)")
_ENTITY_MAJOR = re.compile(r"[\u4e00-\u9fa5]{2,8}专业")
# 2026-11-28 加「科目」：口语问「高中必须选什么科目」不带「要求」二字，原 cues 不中。
# 已知窄缝误伤：「海淀实验小学有哪些科目」会被院校抢占接走——接受（学校+科目几乎必是
# 招生咨询，且实体分支不给答案证据也能走模型兜底）。
_ENTITY_CUES = ("选考", "选科", "科目", "科目要求", "必选", "首选科目", "再选科目",
                "录取", "分数线", "招生", "报考", "专业", "院校")
_ENTITY_LEARN_EXCLUDE = ("怎么学", "如何学", "学习方法", "怎么练", "如何提高")

# 裸专业词表（2026-11-28 P1）：「想学临床医学，高中必须选什么科目」这类题三道规则全绕过——
# 「临床医学」不带「专业」后缀 _ENTITY_MAJOR 不中；口语「什么科目」原 cues 不含；词根零
# 命中后模型把整题判成 learning（R-01 2026-11-27 实测）。补一条：命中本表的裸名视同点名
# 专业。来源不拍脑袋：data/occupation/职业大典.jsonl 高频命中的具体专业名（计算机 85 次，
# 法学/电气工程 3 次，心理学/口腔医学 2 次，临床医学/会计学/软件工程 1 次）；major_map.json
# 只到「类」（临床医学类），不够口语。只收无歧义整词，必须再带选考/招生口径才触发。
_HOT_MAJORS = ("临床医学", "口腔医学", "计算机", "软件工程", "电气工程",
               "法学", "心理学", "会计学")

def route_agent(question, cfg, prev_agent=None, ask_round=0):
    agents = load_experts(cfg=cfg)
    # 1) 制度语汇抢占：词根最长命中会把「体育类目标专业必选哪些科目」判给特长专家
    #    （「体育」2 字先命中），而特长库是教研语料、没有官方溯源，角标链接全会落空。
    #    只要句子里出现制度语汇，这就是选科/升学规则问题，先于一切直接归 admission。
    hits = [w for w in POLICY_WORDS if w and w in question]
    if hits:
        # 让路段：语数外是必考科目、不是选考对象，「制度词+科名+行为词」的组合
        # 几乎都是学科学习规划题——Q17 实测：「高二语文从现在到高考怎么安排」
        # 被「高考」二字整题劫给 admission。此时制度词让路：learning 词根有
        # 命中直接归 learning，没命中回落正常词根最长匹配（不硬塞）。
        # 物理/化学等选考科目不进让路段——Q2 那类「只选物理不选化学」仍是
        # 政策题，抢占必须保住。
        if (any(s in question for s in _GATE_SUBJECTS)
                and any(w in question for w in _GATE_ACTIONS)):
            lrn = next((a for a in agents if a["id"] == "learning"), None)
            lhit = next((k for k in (lrn or {}).get("keywords", []) if k and k in question), None)
            if lrn and lhit:
                return lrn, "rule", "学科学习语境（制度词让路），词根命中「%s」" % lhit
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
    # 3) 点名院校/专业抢占（2026-11-26）：先于普通词根，避免「计算机专业」的
    #    「计算」被 learning 抢走。只在带选考/招生口径时触发，纯学习语境让路。
    m_school = _ENTITY_SCHOOL.search(question)
    m_major = _ENTITY_MAJOR.search(question)
    # 裸专业名与「××专业」并列判定（P1）：命中即视同点名实体，后两道闸门（cues/让路）不变。
    hot = next((w for w in _HOT_MAJORS if w in question), None)
    ent = m_school or m_major or hot
    if ent and any(c in question for c in _ENTITY_CUES) \
            and not any(w in question for w in _ENTITY_LEARN_EXCLUDE):
        adm = next((a for a in agents if a["id"] == "admission"), None)
        if adm:
            name = ent.group(0) if hasattr(ent, "group") else ent
            return adm, "rule", "点名院校/专业「%s」→ 选考/招生口径" % name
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
                        "边界：问制度、规则、计分、资格、时间节点、选科要求"
                        "（某专业要选哪些科目）→ admission；"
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
