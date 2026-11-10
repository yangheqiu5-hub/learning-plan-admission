# -*- coding: utf-8 -*-
"""问诊 · 槽位判定与追问生成。

槽位只从原话和档案里取值，追问只问只有家长知道的取舍。
档案冲突不在这一层处理（见 core.child.detect_updates），这里只负责把它问出来。
"""
import re
import time

import qclog
from core.child import (CITY_WORDS, COUNTRY_WORDS, GAOKAO_WORDS, clean_district,
                        detect_updates, find_district, grade_idx, guess_grade,
                        loc_of, norm_grade)
from core.util import ASK_GROUPS, _dup_field, _similar_label

LOG = qclog.get("app")


SYMPTOM_WORDS = ["粗心", "走神", "坐不住", "拖拉", "磨蹭", "慢", "做错", "不愿", "不想", "注意力", "记不住", "读不懂", "偏科", "厌学", "哭"]


DETAIL_WORDS = ["数学", "语文", "英语", "物理", "化学", "上课", "考试", "测验", "背诵", "阅读", "写字", "老师", "同学", "每天", "每周", "每次", "分钟", "小时", "一年级", "二年级", "三年级", "四年级", "五年级", "六年级", "初一", "初二", "初三", "高一", "高二", "高三", "成绩", "分数", "错题"]


DURATION_WORDS = ["两周", "一个月", "半年", "一年", "很久", "一直", "从小学", "开学", "最近", "上次"]


def slot_from_question(slot, question, child):
    """只从当前这句话里抽取，返回 (值, 来源)。来源：input / profile"""
    key = slot["key"]
    opts = slot.get("options") or []

    def pick_from_options():
        hits = [o for o in opts if o and o.replace(" ", "") in question.replace(" ", "")]
        return hits[0] if hits else None

    if key == "behavior":
        # 既要有症状描述，也要有具体信息（学科/场景/频次/时长），否则视为笼统 → 追问
        if len(question) >= 12 and any(w in question for w in SYMPTOM_WORDS) and any(w in question for w in DETAIL_WORDS):
            return question.strip(), "input"
        return None, None
    if key == "duration":
        hit = [w for w in DURATION_WORDS if w in question]
        return (hit[0], "input") if hit else (None, None)
    if key == "target_year":
        m = re.search(r"(20\d{2})\s*年", question)
        return ("%s 年" % m.group(1), "input") if m else (None, None)
    if key == "grade":
        # 通用槽位：孩子年级/学段。问题里提到以本次为准，否则看档案
        g = guess_grade(question)
        if g:
            return g.replace("小学", "").replace("初中", "初").replace("高中", "高"), "input"
        if child.get("grade"):
            return child["grade"], "profile"
        return None, None
    if key == "district":
        d = find_district(question)
        if d:
            return d, "input"
        city_hit = next((c for c in CITY_WORDS if c in question), None)
        if city_hit:
            # 只说了城市：档案同城有区县就静默补全，否则追问到区县级
            if child.get("district") and city_hit[:2] in ((child.get("city") or "") + (child.get("province") or "")):
                return city_hit + child["district"], "profile"
            return None, None
        if child.get("district") and child.get("city"):
            return loc_of(child), "profile"
        return None, None
    picked = pick_from_options()
    if picked:
        return picked, "input"
    intent = child.get("intention") or {}
    mapped = {
        "interest": intent.get("interest"),
        "direction": intent.get("direction"),
        "country": intent.get("country"),
        "budget": intent.get("invest"),
        "foundation": intent.get("foundation"),
    }.get(key)
    if mapped:
        return mapped, "profile"
    return None, None


def derived_slot_value(slot, question, child):
    """target_year 是可推算字段：不弹窗问人，按学段节点直接算。

    问大学/出境 → 高考年；问小学段 → 小升初年；初中段 → 中考年。
    """
    if slot.get("key") != "target_year":
        return None
    i = grade_idx(child)
    if i is None:
        return None
    y = time.localtime().tm_year
    if any(w in question for w in GAOKAO_WORDS):
        return "%d 年" % (y + 12 - i)
    if i <= 5:
        return "%d 年" % (y + 6 - i)
    if i <= 8:
        return "%d 年" % (y + 9 - i)
    return "%d 年" % (y + 12 - i)




DIALOG_NEVER_WRITES_PROFILE = True


def ask_conflict(question, child, answered=()):
    """档案与本次提问不一致 → 先问按哪个算，不许静默改档案。

    这是「档案被一句话改掉」的唯一正确处置：把冲突摊到家长面前，
    而不是替家长决定谁对。答案会决定本轮用哪个值，以及要不要写回档案。
    """
    out = []
    for u in detect_updates(question, child):
        if ("冲突：" + u["key"]) in answered:
            continue
        old = u["old"] or "未填"
        out.append({
            "key": "冲突：" + u["key"],
            "label": "档案里记的是「%s」，您刚提到「%s」，按哪个算？" % (old, u["value"]),
            "why": "这两个值对应的路线和时间窗口完全不同，按错了整篇都白写",
            "options": [
                "按我刚说的：%s" % u["value"],
                "按档案：%s（刚才是在举例或说别人家孩子）" % old,
                "先不改，两种都按",
            ],
            "rec": "按我刚说的：%s" % u["value"],
            "_field": u["key"],
            "_value": u["value"],
        })
    return out


def _apply_conflict(field, answer, question, child, slots, ctx, trace):
    """裁决「档案 vs 本次提问」。裁决结果只进本会话上下文，档案保持原样。"""
    old = child.get(field) or ""
    if field == "grade":
        new_val, label = guess_grade(question) or "", "就读年级"
    else:
        new_val, label = clean_district(find_district(question) or ""), "区 / 县"
    if answer.startswith("按我刚说的"):
        slots[field] = new_val + "（本会话）"
        ctx[field] = new_val
        trace.append({"code": "S-05", "text": "冲突裁决：本会话按「%s」作答，档案仍为「%s」，未修改" % (
            new_val, old or "未填")})
    elif answer.startswith("按档案"):
        slots[field] = old + "（以档案为准）"
        trace.append({"code": "S-05", "text": "冲突裁决：%s 按档案「%s」，本次提到的值不采用" % (
            label, old or "未填")})
    else:
        slots[field] = "%s（本次）/ %s（档案）" % (new_val, old or "未填")
        trace.append({"code": "S-05", "text": "冲突未裁决：%s 两种取值都保留，回答需分别说明" % label})


ASK_TOTAL_MAX = 5  # 一次最多问 5 条：再多家长就不填了，等于没问


def plan_clarify(intent, question, child, answered=None, llm_ask=None):
    """生成本轮追问，一次问够。

    追问完全由模型出（INTENT_SYS 八原则：冲突最优先、只问决策、anchor 锚点、
    依赖排序、专家视角），代码只保留两类职责：

    1. 机械校验——在 _parse_ask 里做完了（格式/锚点/去重/条数），这里只做
       模型条目与冲突条目之间的去重；
    2. 冲突兜底——「一句话改档案」是红线，不能押注模型不漏检：
       模型问过冲突（_similar_label 兜得住「档案里…海淀区…」这类措辞差异）
       就不重复，模型漏了而代码检出冲突时，补发一条固定话术的裁决问。
       冲突条目允许超出 ask_max，但总量不超过 ASK_TOTAL_MAX。

    已退役、职责移交提示词的手写规则：ask_tense（时间错位）、ask_money
    （预算口径）、ask_from_intent（premises 前提集 + scope 词表）、
    专家必填槽位硬下发表单（judge_slots 的 missing 只进响应不再进表单）。
    """
    learned = dict((child or {}).get("learned") or {})
    for k in (answered or ()):
        learned.setdefault(k, {"v": ""})

    limit = min(ASK_TOTAL_MAX, int((intent or {}).get("ask_max") or 3))
    fields, used = [], set()
    for a in (llm_ask or []):
        if len(fields) >= limit:
            break
        if a.get("key") in used or a.get("key") in learned or _dup_field(a, fields):
            continue
        # 和已收下的追问撞车（「孩子具体是什么表现」vs「孩子最让您头疼的具体表现」）
        if any(_similar_label(a["label"], f.get("label")) for f in fields):
            continue
        fields.append(a)
        used.add(a["key"])

    # 冲突兜底（红线，允许超出类型配额）
    out = list(fields)
    for f in ask_conflict(question, child, answered or ()):
        if len(out) >= ASK_TOTAL_MAX:
            break
        if f["key"] in used or _dup_field(f, out):
            continue
        if any(_similar_label(f["label"], x.get("label")) for x in out):
            continue
        out.append(f)
        used.add(f["key"])
    return out


def slot_value(slot, question, child):
    """顺序：可推算的字段先算 → 这句话里说的 → 档案里记录过的。"""
    dv = derived_slot_value(slot, question, child)
    if dv:
        return dv, "derived"
    val, src = slot_from_question(slot, question, child)
    if val:
        return val, src
    lv = ((child.get("learned") or {}).get(slot["key"]) or {}).get("v")
    if lv:
        return lv, "learned"
    return None, None


def judge_slots(agent, question, child, cfg=None):
    """槽位判定。返回 (slots, missing, trace, ctx)。

    ctx 是本轮从对话里得到的值，只作本次会话的上下文，不回写档案。
    档案（child）在本函数里只读，一个字都不改。
    cfg 里的 routing.universal_slots（如年级）是跨专家通用槽位，追加到专家槽位之后，
    key 重复时专家槽位优先。
    """
    slots, missing, trace, ctx = {}, [], [], {}
    agent_slots = agent.get("slots") or []
    seen = {s["key"] for s in agent_slots}
    universal = [u for u in ((cfg or {}).get("routing") or {}).get("universal_slots", [])
                 if u.get("key") not in seen]
    for s in list(agent_slots) + universal:
        if s["key"] == "country" and not any(w in question for w in COUNTRY_WORDS):
            trace.append({"code": "S-02", "text": "槽位「目标国家或地区」与本题无关，不注入"})
            continue
        val, src = slot_value(s, question, child)
        if val:
            if src == "derived":
                slots[s["key"]] = val + "（按年级推算）"
                trace.append({"code": "S-02", "text": "槽位「%s」按%s推算为 %s，不问人" % (
                    s["label"], child.get("grade") or "年级", val)})
            elif src == "learned":
                slots[s["key"]] = val + "（档案已记录）"
                trace.append({"code": "S-02", "text": "槽位「%s」已记录在档案，不再追问" % s["label"]})
            elif src == "profile":
                slots[s["key"]] = val
                trace.append({"code": "S-02", "text": "槽位「%s」取自档案（%s）" % (s["label"], "按区县执行" if s["key"] == "district" else "无需追问")})
            else:
                slots[s["key"]] = val
                ctx[s["key"]] = val
                trace.append({"code": "S-02", "text": "槽位「%s」本次取 %s（本会话上下文，不写档案）" % (
                    s["label"], val)})
        elif s.get("required"):
            missing.append(s)
            trace.append({"code": "S-02", "text": "槽位「%s」档案无记录 → 是否追问由模型按本题判断，不硬下发表单" % s["label"]})
        else:
            trace.append({"code": "S-02", "text": "槽位「%s」缺失但非必需，不打断作答" % s["label"]})
    return slots, missing, trace, ctx
