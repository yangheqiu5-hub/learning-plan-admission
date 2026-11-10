# -*- coding: utf-8 -*-
"""跨层通用的小工具：文本相似度、回声检测、字段去重。

放在 core 是为了打断 intake 内部两个模块的互相依赖：
追问要用它，意图解析也要用它。
"""
import re

# 追问字段归组：同一组里只保留一条。「时间窗口」和「目标截止」问的是同一件事，
# 两个都问家长会觉得重复，模型又看不见这层语义，只能靠这张表。
ASK_GROUPS = {"时间定位": "时间", "时间窗口": "时间", "落地时间": "时间",
              "目标截止": "时间", "当前起点": "起点", "当前阶段": "起点"}


def _echo_question(label, question):
    """追问里出现问题原句的连续片段，就是复述，不是追问。"""
    q = re.sub(r"[，。？！、,?！\s]", "", question or "")
    t = re.sub(r"[，。？！、,?！\s]", "", label or "")
    for n in (14, 12, 10, 8):
        for i in range(0, max(0, len(q) - n) + 1):
            if q[i:i + n] in t:
                return True
    return False


def _similar_label(a, b):
    """两条追问问的是不是同一件事：共享 4 个以上汉字就算重复。

    「孩子具体是什么表现」和「孩子最让您头疼的具体表现」共享 7 个字，
    家长看到的就是同一个问题问了两次。
    """
    x = set(re.sub(r"[^\u4e00-\u9fa5a-zA-Z0-9]", "", a or ""))
    y = set(re.sub(r"[^\u4e00-\u9fa5a-zA-Z0-9]", "", b or ""))
    return len(x & y) >= 4


def _dup_field(f, fields):
    g = ASK_GROUPS.get(f.get("key"))
    return bool(g) and any(ASK_GROUPS.get(x.get("key")) == g for x in fields)
