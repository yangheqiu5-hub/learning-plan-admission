# -*- coding: utf-8 -*-
"""通用入口复合问题拆分：汇总装配提示词与保真校验（ADR-0085）。

职责只有三件，全部是确定性代码 + 一次汇总提示词：
- assembly_messages：把各路子答案组装成分节并列的答复（只组装，不概括、不删事实）；
- fidelity_missing：校验子答案里的引用编号 [n] 与关键数字是否都出现在汇总稿里；
- raw_concat：保底降级——原样拼接子答案（零丢失，带小节标题）。
"""

import re

_NUM_RE = re.compile(r"\d+(?:\+\d+){1,4}|\d[\d,]*(?:\.\d+)?%?")
_CITE_RE = re.compile(r"\[(\d{1,3})\]")


def assembly_messages(question, sub_pairs):
    """组装提示词。sub_pairs = [{agent_name, question, answer}, ...]（顺序即小节顺序）。"""
    parts = []
    for i, p in enumerate(sub_pairs, 1):
        parts.append("【第 %d 部分】领域：%s\n子问题：%s\n专家回答：\n%s" % (
            i, p.get("agent_name") or "", p.get("question") or "", p.get("answer") or ""))
    system = """你在给家长整理一份答复：家长一句话里同时问了两个领域的问题，两个领域的专家已经分别写好了各自的回答（见用户消息）。
你的任务只是把这两份回答组装成结构清晰的答复，必须遵守：
1. 开头先用 1 句话总述，不超过 60 字，直接点明下面分领域说明；不要复述问题、不要寒暄。
2. 依次为每个子问题写一个二级标题，标题用对应的领域名（如「## 高中选科」「## 学科规划」），标题下原样放入该专家的回答正文。
3. 禁止删减、概括、改写专家回答里的事实、数字、条件、引用编号（[1] 这类）与「官方原文」链接；只允许加过渡句、统一标题层级与列表符号，不得把两部分融合改写。
4. 不得新增任何 [n] 引用编号，不得新增或改写任何网址；不得出现「根据某专家」「子答案」这类内部说法。
5. 不要另写「给您的提醒」「下一步可以问」等新章节，不要解释你做了什么；只用 Markdown 二级标题。
直接输出最终答复正文。"""
    user = "家长原问题：%s\n\n%s" % (question or "", "\n\n".join(parts))
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _num_tokens(text):
    """抽关键数字：多段式（3+1+2）、带小数点/百分号/千分位、或 2 位及以上的数字串。
    单个裸数字（如列表序号「1.」）不算——避免格式差异造成误判。"""
    out = []
    for m in _NUM_RE.finditer(text or ""):
        tok = m.group(0)
        if "+" in tok or "." in tok or "%" in tok or "," in tok or len(tok) >= 2:
            out.append(tok)
    return out


def _norm_numeric_text(s):
    """比对用格式归一：全角数字/％转半角、千分位逗号去除。

    只做写法归一，不改数值：88% 与「约九成」仍视为不同（保真口径要求数字精度
    原样保留；模型真改写了会被判缺失 → 重试一次 → 仍缺走原样拼接兜底）。
    """
    s = str(s or "")
    s = s.translate(str.maketrans("０１２３４５６７８９％", "0123456789%"))
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    return s


def fidelity_missing(sub_answers, final_text):
    """子答案里出现的引用编号 [n] 与关键数字，是否都还在汇总稿里。

    返回缺失 token 列表（去重、按出现顺序）；空列表 = 通过。
    只看「在不在」，语义改写由汇总 prompt 约束，不在这里判。
    """
    final = _norm_numeric_text(final_text)
    missing, seen = [], set()
    for ans in sub_answers or []:
        t = _norm_numeric_text(ans)
        toks = ["[%s]" % m.group(1) for m in _CITE_RE.finditer(t)]
        toks += _num_tokens(t)
        for tok in toks:
            if tok and tok not in final and tok not in seen:
                seen.add(tok)
                missing.append(tok)
    return missing


def raw_concat(sub_pairs):
    """降级用：原样拼接子答案（不删不改），带一句总述与小节标题。"""
    names = [p.get("agent_name") or "" for p in sub_pairs if p.get("agent_name")]
    if names:
        intro = "您的问题涉及%s，下面分部分说明。" % "和".join("「%s」" % n for n in names)
    else:
        intro = "下面分部分说明。"
    parts = [intro]
    for p in sub_pairs:
        parts.append("## %s\n\n%s" % (p.get("agent_name") or "补充",
                                      (p.get("answer") or "").strip()))
    return "\n\n".join(parts)
