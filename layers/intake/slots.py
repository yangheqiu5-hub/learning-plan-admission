# -*- coding: utf-8 -*-
"""问诊 · 槽位判定与追问生成。

槽位只从原话和档案里取值，追问只问只有家长知道的取舍。
档案冲突不在这一层处理（见 core.child.detect_updates），这里只负责把它问出来。
"""
import re

import qclog
from core.child import (CITY_WORDS, COUNTRY_WORDS, GAOKAO_WORDS, clean_district,
                        detect_updates, explicit_grade, find_district, grade_from_model,
                        grade_idx, grade_spans, guess_grade, loc_of, norm_grade,
                        school_year, seq_grades, stage_conflict)


LOG = qclog.get("app")


SYMPTOM_WORDS = ["粗心", "走神", "坐不住", "拖拉", "磨蹭", "慢", "做错", "不愿", "不想", "注意力", "记不住", "读不懂", "偏科", "厌学", "哭"]


DETAIL_WORDS = ["数学", "语文", "英语", "物理", "化学", "上课", "考试", "测验", "背诵", "阅读", "写字", "老师", "同学", "每天", "每周", "每次", "分钟", "小时", "一年级", "二年级", "三年级", "四年级", "五年级", "六年级", "初一", "初二", "初三", "高一", "高二", "高三", "成绩", "分数", "错题"]


DURATION_WORDS = ["两周", "一个月", "半年", "一年", "很久", "一直", "从小学", "开学", "最近", "上次"]


def grade_needs_model(question):
    """代码认不出的情形才值得问一次模型：一句话里出现两个以上年级词。

    纯正则能确定的（一句一个年级词、列举、课本、别人家孩子）一律不问模型——
    每问多一次 1-2 秒调用不划算，而且规则写死才可复现、可解释（ADR-0042 决策 3）。
    """
    return len(seq_grades(question or "")) >= 2


_GENERAL_LEAD = re.compile(
    r"^(?:小学|初中|高中|幼儿园)?[一二三四五六七八九1-9]\s*年级(?:开始|的话|以后|的时候|要不要|该不该|怎么|如何|学|的)")


def _general_grade_sentence(question):
    """整句就是在泛指某个年级（「二年级开始学奥数合适吗」）？是的话不值得调模型（ADR-0042）。"""
    return bool(_GENERAL_LEAD.match((question or "").strip()))


def grade_timeout(cfg):
    """兜底调用的超时：intent.grade_guard.timeout，缺省 6 秒。

    这是「答不答题都要先过」的一步，宁可让它超时回落档案，也不能把主流程拖住。
    """
    gg = ((cfg or {}).get("intent") or {}).get("grade_guard") or {}
    try:
        return float(gg.get("timeout", 6) or 0) or 6.0
    except Exception:
        return 6.0


def slot_from_question(slot, question, child, cfg=None, decided=""):
    """只从当前这句话里抽取，返回 (值, 来源)。来源：input / profile / decided"""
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
        # 通用槽位：孩子年级/学段。只有原话**明确**说了自家孩子现在几年级才以本次为准，
        # 否则一律用档案（用户口径 2026-12-01；ADR-0042）。
        # 「小学三、四、五、六年级怎么规划」是列举、「三年级的内容都跟不上」说的是课本、
        # 「孩子现在三年级，老二五年级」是两个孩子——这些都不算明确说，回落到档案。
        g = explicit_grade(question, child)
        if g and g.startswith("conflict:"):
            # 跨学段换年级：与本会话已确认的口径一致就直接沿用，不再重问（ADR-0046）；
            # 不一致才挂起，由 ask_conflict 让家长再裁决一次（不走模型、不直接改口径）
            named = g[len("conflict:"):]
            if decided and norm_grade(named) == norm_grade(decided):
                return decided, "input_grade_same"
            return named, "input_grade"
        if g:
            LOG.info("[S-02] 年级判定：原话明确提出「%s」，本次以它为准（档案 %s）",
                     g, child.get("grade") or "未填")
        if not g and not _general_grade_sentence(question) and grade_needs_model(question):
            # 罕见情形（一句话两个孩子、又都没带「老二/老大」这类提示）：代码认不出才问一次模型，
            # 失败/超时回落档案，绝不阻塞主流程。家长本来就在泛指某个年级（「小学三、四、五、
            # 六年级」「二年级开始学奥数」）时不问——问出来的也不是自家孩子现在的年级。
            try:
                g = grade_from_model(question, child, cfg, timeout=grade_timeout(cfg))
            except Exception as exc:  # 兜底本身不能把主流程带崩（ADR-0042）
                LOG.warning("[G-16] 年级模型兜底失败：%s → 回落档案", exc)
                g = None
            LOG.info("[S-02] 年级判定：代码认不出，模型兜底 → %s", g or "无（回落到档案）")
        if g:
            return g.replace("小学", "").replace("初中", "初").replace("高中", "高"), "input"
        stage = stage_conflict(question, decided or child.get("grade") or "")
        if stage:
            # 只提了另一个学段、没点年级（ADR-0046）：「小学阶段…」不是孩子现在几年级，
            # 但确实和档案不一致 → 按冲突挂起，问一次，确认后整场沿用
            return stage, "input_grade"
        if decided:
            # 本会话已确认的年级口径优先于档案（ADR-0046）：家长确认过一次，
            # 后面不点年级的题也按这个年级答，直到出现新的冲突。
            return decided, "decided"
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
    y = school_year()
    if any(w in question for w in GAOKAO_WORDS):
        return "%d 年" % (y + 12 - i)
    if i <= 5:
        return "%d 年" % (y + 6 - i)
    if i <= 8:
        return "%d 年" % (y + 9 - i)
    return "%d 年" % (y + 12 - i)




DIALOG_NEVER_WRITES_PROFILE = True


def ask_conflict(question, child, answered=(), decided=""):
    """档案与本次提问不一致 → 先问按哪个算，不许静默改档案。

    这是「档案被一句话改掉」的唯一正确处置：把冲突摊到家长面前，
    而不是替家长决定谁对。四个选项各自的理由要写对位置：
    「举例/别人家孩子」是「按我刚说的」的理由（问的不是档案里这个孩子，
    所以答案完全不结合档案）；「问题里说错了」是「按档案」的理由。
    decided 是本会话已确认的年级口径（ADR-0046）：同一口径不再问第二次，
    只有出现新年级时才再问一次，措辞里要把前面确认过的口径带上。
    """
    out = []
    for u in detect_updates(question, child, decided):
        if ("冲突：" + u["key"]) in answered:
            continue
        # 措辞/选项里的「档案」必须是档案里的真实年级（u["old"] 在已确认口径时是口径值）
        arch = ((child or {}).get("grade") if u["key"] == "grade" else None) or u["old"] or "未填"
        old = u["old"] or "未填"
        # explicit_grade 用「conflict:」前缀标记「跨学段换年级」，那是给代码看的哨兵，
        # 不能原样写进选项——家长会看到「按我刚说的（conflict:五年级，…）」这种乱码
        val = clean_conflict_value(u["value"])
        # 与本会话已确认的年级口径一致 → 不算新冲突，不再问第二次（ADR-0046）
        if u["key"] == "grade" and decided and norm_grade(val) == norm_grade(decided):
            continue
        label = "档案里记的是「%s」，您刚提到「%s」，按哪个算？" % (old, val)
        if u["key"] == "grade" and decided:
            # 已经确认过口径，这里是新年级才再问一次
            if norm_grade(decided) != norm_grade(old):
                label = "这轮提到「%s」，本会话前面确认按「%s」算，现在按哪个算？" % (val, decided)
            else:
                label = "这轮提到「%s」，本会话前面确认按「%s」算，档案记的是「%s」，现在按哪个算？" % (
                    val, decided, arch)
        out.append({
            "key": "冲突：" + u["key"],
            "label": label,
            "why": "这两个值对应的路线和时间窗口完全不同，按错了整篇都白写",
            "options": (
                [
                    # 年级不再列「举例/别家孩子」：口径已定下来后再换年级，基本都是想按新年级看；
                    # 真在举例的话家长本来就会自己说一句（2026-12-03 去重，原来「还不确定」还重复了一条）
                    "按我刚说的（%s，这次就按这个年级看）" % val,
                    "按照档案（%s，我问题里面的信息写错了）" % arch,
                    "两种都给出答案",
                    "还不确定",
                ] if u["key"] == "grade" else [
                    "按我刚说的（%s，问的不是档案里这个孩子）" % val,
                    "按照档案（%s，我问题里面的信息写错了）" % (u["old"] or "未填"),
                    "两种都给出答案",
                    "还不确定",
                ]
            ),
            # 年级默认推「就按这个年级看」：家长主动换年级问，多半是想按新年级看规划
            "rec": ("按我刚说的（%s，这次就按这个年级看）" if u["key"] == "grade"
                    else "按我刚说的（%s，我是在举例或说别人家的孩子）") % val,
            "_field": u["key"],
            "_value": u["value"],
        })
    return out


def clean_conflict_value(value):
    """把 explicit_grade 的「conflict:X」去掉前缀，只留家长认得的 X。"""
    v = str(value or "")
    return v[len("conflict:"):] if v.startswith("conflict:") else v


def session_grade(sess_ctx, child):
    """本会话已确认的年级口径（ADR-0046）。

    只有家长在冲突裁决里选过「按我说的/还不确定」才存在；「照档案」不产生口径。
    与档案同值时视为不存在（没有分歧就不该有独立口径）。
    """
    ctx = sess_ctx or {}
    g = str(ctx.get("grade") or "").strip()
    if not g or ctx.get("_conflict") not in ("grade", "mine", "unsure"):
        return ""
    kid = str(child.get("grade") or "").strip()
    if not kid or norm_grade(g) == norm_grade(kid):
        return ""
    return g


def _apply_conflict(field, answer, question, child, slots, ctx, trace, decided=""):
    """裁决「档案 vs 本次提问」。裁决结果只进本会话上下文，档案保持原样。

    分支（ADR-0015 / ADR-0046）：
      mine    按我刚说的、并且在举例/说别人家孩子——答案完全不结合档案（整档案屏蔽）；
      grade   按我刚说的、这次就按这个年级看——只换年级口径，其余照档案，本会话后续沿用；
      profile 按档案——问题里的值是笔误，照档案答，并撤销本会话的年级口径；
      both    两种都给——双版本，每版开头标注口径；
      unsure  还不确定——先按问题原样答，档案不参与，提示档案页可改。
    裁决模式写进 ctx["_conflict"]，由 prepare 据此组 mask 与 answer_note。
    """
    old = child.get(field) or ""
    if field == "grade":
        # 用 explicit_grade：家长换个年级问（「按五年级算」）要认得出，
        # 顺带提到的年级（「初二数学怎么提」）不该被当成「本次说的值」。
        # 跨学段时它返回「conflict:X」，这里同样要去掉哨兵前缀——这个值会写进
        # slots / ctx 并进提示词和口径说明，带前缀就等于让模型读「conflict:五年级」。
        new_val = clean_conflict_value(explicit_grade(question, child) or guess_grade(question) or "")
        label = "就读年级"
    else:
        new_val, label = clean_district(find_district(question) or ""), "区 / 县"
    if answer.startswith("按我刚说的"):
        # 两个「按我说的」语义不同（ADR-0046）：
        #   举例/别人家孩子 → 整档案不参与（mask=*），沿用 ADR-0015 的老口径；
        #   这次就按这个年级看 → 只换年级口径，其余照档案，并且本会话后续一路沿用，
        #   直到出现与它不一致的新年级再问一次。
        if field == "grade" and not ("举例" in answer or "别人家" in answer or "别的孩子" in answer):
            slots[field] = new_val + "（家长本次说明）"
            ctx[field] = new_val
            ctx["_conflict"] = "grade"
            trace.append({"code": "S-05", "text": "冲突裁决：本会话按「%s」年级口径答（档案「%s」不改），后续题沿用，出现新年级再问" % (
                new_val, old or "未填")})
        else:
            slots[field] = new_val + "（本会话）"
            ctx[field] = new_val
            ctx["_conflict"] = "mine"
            trace.append({"code": "S-05", "text": "冲突裁决：按「%s」算（举例/别家孩子），本答案不使用档案；档案仍为「%s」，未修改" % (
                new_val, old or "未填")})
    elif answer.startswith("还不确定"):
        slots[field] = new_val + "（本会话，口径未确认）"
        ctx[field] = new_val
        ctx["_conflict"] = "unsure"
        trace.append({"code": "S-05", "text": "冲突未定：先按「%s」答且不使用档案（档案仍为「%s」），提示家长可在档案页更新" % (
            new_val, old or "未填")})
    elif answer.startswith("按档案") or answer.startswith("按照档案"):
        slots[field] = old + "（以档案为准）"
        # 撤销本会话口径，后续题回到档案（ADR-0046）：否则旧的裁决值会一直盖住档案
        ctx.pop(field, None)
        ctx["_conflict"] = "profile"
        trace.append({"code": "S-05", "text": "冲突裁决：%s 按档案「%s」，本次提到的值不采用" % (
            label, old or "未填")})
    else:
        slots[field] = "%s（本次）/ %s（档案）" % (new_val, old or "未填")
        ctx["_conflict"] = "both"
        trace.append({"code": "S-05", "text": "冲突裁决：两种口径都答，每版需分别标注（%s / %s）" % (
            new_val, old or "未填")})


ASK_TOTAL_MAX = 6  # 每轮追问条数硬上限：一轮问完整个前沿，提示词建议 2—4 条


def frontier_only(fields, tree, answered):
    """按决策树剪一遍本轮追问：前提还没定的，一律推到下一轮。

    这条不交给提示词。依赖顺序是结构问题，模型天生爱按「这个话题接下来还想知道什么」
    往下问，实测会把「要不要跨区」和它的父节点「锁定哪所学校」放进同一轮——
    家长还没说锁哪所学校，问要不要跨区就是在猜。

    判定：某条的 tree.dep 不在「已定」里 → 本轮不问。已定 = 以前答过的（answered）
    或家长原话/档案里给过的（answered 里同样有）；同一轮里排在前面的那条不算已定，
    所以父子同轮时子会被推走。
    """
    dep = {n["d"]: n["dep"] for n in (tree or []) if n.get("d")}
    if not dep:
        return fields
    for f in fields:
        if f["key"] not in dep:
            LOG.info("[P-06] 追问「%s」不在决策树上（模型临时加的，已保留但留痕）", f["key"])
    settled = set(str(x) for x in (answered or ()))
    kept = []
    for f in fields:
        d = dep.get(f["key"])
        if d and d not in settled:
            LOG.info("[P-06] 推到下一轮：「%s」的前提「%s」还没定", f["key"], d)
            continue
        kept.append(f)
    return kept


def plan_clarify(intent, question, child, answered=None, llm_ask=None, ask_round=0, tree=None):
    """生成本轮追问。问什么、问几个、要不要推荐答案，全部由提示词决定。

    代码只做三件与内容无关的事：
    1. 条数封顶（ASK_TOTAL_MAX），并把「已经答过的 key」挡掉，避免同一轮内重复渲染；
    2. 冲突兜底——只有在模型一条追问都没给、而代码确实检出档案冲突时才补一条。
       这是「一句话改档案」的数据安全红线，不属于追问质量判断，所以保留；
    3. 打日志，方便回溯这一轮为什么问 / 为什么没问。

    已删除的代码级内容判断：anchor 是否在原句、是否反问事实、是否复述原句、
    是否把升学前提套到非升学题、语义相似去重（_similar_label / _dup_field /
    ASK_GROUPS）。这些闸门曾经误杀过合格追问，而它们本来该由提示词的
    问诊官纪律负责。
    """
    limit = min(ASK_TOTAL_MAX, int((intent or {}).get("ask_max") or ASK_TOTAL_MAX))
    fields, used = [], set()
    for a in (llm_ask or []):
        if len(fields) >= limit:
            break
        key = a.get("key")
        if not key or key in used or key in (answered or ()):
            continue
        fields.append(a)
        used.add(key)

    fields = frontier_only(fields, tree, answered or ())
    if fields:
        return fields

    # 模型零追问时的冲突兜底（红线）：只补一条，且只在真检出冲突时补
    for f in ask_conflict(question, child, answered or ()):
        if f["key"] in used:
            continue
        LOG.info("[P-06] 模型未给追问，代码补冲突裁决问 | %s", f["label"])
        return [f][:limit]
    return []


def slot_value(slot, question, child, cfg=None, decided=""):
    """顺序：可推算的字段先算 → 这句话里说的（含本会话口径）→ 档案里记录过的。"""
    dv = derived_slot_value(slot, question, child)
    if dv:
        return dv, "derived"
    val, src = slot_from_question(slot, question, child, cfg, decided)
    if val and slot["key"] == "grade" and src == "input":
        # 给模型一个确定信号：这条例外（ADR-0042）。档案与它冲突时以它为准。
        return val, "input_grade"
    if val:
        return val, src
    lv = ((child.get("learned") or {}).get(slot["key"]) or {}).get("v")
    if lv:
        return lv, "learned"
    return None, None


def judge_slots(agent, question, child, cfg=None, decided=""):
    """槽位判定。返回 (slots, missing, trace, ctx)。

    decided 是本会话已裁决的年级口径（ADR-0046）：家长在冲突里确认过一次就一路沿用，
    不再每轮重问；只有出现与它也不一致的新年级时才再问一次。
    ctx 是本轮从对话里得到的值，只作本次会话的上下文，不回写档案。
    档案（child）在本函数里只读，一个字都不改。
    cfg 里的 routing.universal_slots（如年级）是跨专家通用槽位，追加到专家槽位之后，
    key 重复时专家槽位优先。
    """
    slots, missing, trace, ctx = {}, [], [], {}
    hold_grade = ""
    agent_slots = agent.get("slots") or []
    seen = {s["key"] for s in agent_slots}
    universal = [u for u in ((cfg or {}).get("routing") or {}).get("universal_slots", [])
                 if u.get("key") not in seen]
    for s in list(agent_slots) + universal:
        if s["key"] == "country" and not any(w in question for w in COUNTRY_WORDS):
            trace.append({"code": "S-02", "text": "槽位「目标国家或地区」与本题无关，不注入"})
            continue
        val, src = slot_value(s, question, child, cfg, decided)
        if val:
            if src == "input_grade":
                # 原话明确提出，但当前口径（本会话裁决优先，其次档案）是另一个年级
                # → 先不采用，由家长裁决（ask_conflict 会问，P-06；同值直接采用）。
                cur = decided or (child.get("grade") or "")
                if cur and norm_grade(cur) != norm_grade(val):
                    hold_grade = val
                    # 沿用上一轮家长确认的口径，又要为新的年级再问一次：标记必须用
                    # 「（家长本次说明）」，否则 reconcile_grade 会按档案把它盖掉，
                    # 家长还没裁决的这几轮就悄悄换了年级
                    slots[s["key"]] = cur + ("（家长本次说明）" if decided else "（档案）")
                    trace.append({"code": "S-02", "text": "槽位「%s」原话说 %s，%s记 %s → 先按%s，是否改用本次由家长裁决" % (
                        s["label"], val, "本会话口径" if decided else "档案", cur,
                        "本会话口径" if decided else "档案")})
                else:
                    slots[s["key"]] = val + "（家长本次说明）"
                    ctx[s["key"]] = val
                    trace.append({"code": "S-02", "text": "槽位「%s」原话明确提出 %s（档案 %s）" % (
                        s["label"], val, child.get("grade") or "未填")})
            elif src == "input_grade_same":
                # 与本会话已确认的年级口径一致：沿用，不再弹第二次（ADR-0046）
                slots[s["key"]] = val + "（家长本次说明）"
                trace.append({"code": "S-02", "text": "槽位「%s」原话说 %s，与本会话已确认口径一致 → 直接沿用" % (
                    s["label"], val)})
            elif src == "decided":
                # 本会话已确认的年级口径：不点年级的题也按它答，直到出现新冲突（ADR-0046）
                slots[s["key"]] = val + "（家长本次说明）"
                trace.append({"code": "S-02", "text": "槽位「%s」沿用本会话已确认的年级 %s（档案 %s）" % (
                    s["label"], val, child.get("grade") or "未填")})
            elif src == "derived":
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
    if hold_grade:
        # 档案与本次不一致的年级：只告诉调用方「本次说的是哪个」，不写 ctx（ctx 是已裁决口径）
        ctx["_grade_hold"] = hold_grade
    return slots, missing, trace, ctx
