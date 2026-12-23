# -*- coding: utf-8 -*-
"""合成 · 提示词拼装。

把四类输入装进一个 system prompt：统一要求 + 本题骨架 + 时效闸门 + 医疗边界，
再拼上档案、本次已知信息、参考资料。这里只做拼装，不做判断。
"""
import json
import os

from core.child import (child_brief, explicit_province as child_explicit_province, loc_of,
                        question_mode as child_question_mode)
from core.answer_gate import (display_scope, clean_internal_words, is_training_source,
                              TRAINING_LABEL)
from core import curriculum as curriculum_mod
from core import plan_brief as plan_brief_mod
from core import plan_check as plan_check_mod
from layers.intake.intent import intent_block, length_enforce

_DETAIL_PROMPT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "plugins", "learning", "prompt_detail_plan.md")

def profile_facts(child):
    """给模型看的档案事实：换算好的时间轴 + 有值的结构化字段。

    原来这里直接 json.dumps 整个 child，模型只看到 grade:「三年级」，
    自己拿年级去减高考，实测算出「距高考 5-6 年」（实际 10 年）。
    年份换算必须在代码里做完，模型只负责引用。
    """
    # 空白档案要写成「什么都没有」，不能只写「档案待完善」：
    # 模型看到含糊的两个字会自己补一个年级再往下推，错得比没档案更彻底。
    filled = any([
        (child or {}).get("grade"),
        loc_of(child),
        any(v for v in ((child or {}).get("intention") or {}).values()),
        (child or {}).get("potential"),
    ])
    if not filled:
        return "（未填写：年级、区县、预算、目标方向一概没有，禁止假定任何一项）"
    lines = [child_brief(child)]
    extra = {}
    for k in ("intention", "potential"):
        v = child.get(k)
        if isinstance(v, dict) and any(v.values()):
            extra[k] = {kk: vv for kk, vv in v.items() if vv}
        elif isinstance(v, str) and v:
            extra[k] = v
    if extra:
        lines.append(json.dumps(extra, ensure_ascii=False))
    return "\n".join(lines)


_GRADE_TAGS = ("（家长本次说明）", "（本会话已知）", "（本会话）")


def reconcile_grade(child, slots):
    """年级只留一个值，并且和【孩子档案】里的年级一处不差地相同（ADR-0042）。

    线上实测：档案写三年级，提示词里【孩子档案】是三年级、【本次已知信息】却是
    「孩子现在的年级：六年级」，模型按规则 12 认了六年级，页头还显示三年级——
    同一个系统提示词里出现两个年级，模型迟早会挑错那个。
    家长主动换年级 → 那个值带上「（家长本次说明）」，并明确告诉模型这次不用档案的年级；
    其余来源一律用档案里的年级（档案为空时保留原值，让它去追问）。
    """
    if not isinstance(slots, dict) or "grade" not in slots:
        return slots
    out = dict(slots)
    val = str(out.get("grade") or "")
    marked = any(t in val for t in _GRADE_TAGS)
    kid = ((child or {}).get("grade") or "").strip()
    if not marked or "（家长本次说明）" not in val:
        # 未标记，或者只有「（本会话已知）」这类残留标记：一律用档案（ADR-0042 闸门兜底）
        out["grade"] = kid if kid else val.replace("（本会话已知）", "").replace("（本会话）", "").strip()
    elif "（家长本次说明）" in val:
        base = val.replace("（家长本次说明）", "").strip()
        if kid:
            out["grade"] = "%s（家长本次说明；这次不用档案里的「%s」）" % (base, kid)
        else:
            out["grade"] = base + "（家长本次说明）"
    return out


def coverage_rule(coverage):
    """只在一段可用证据都没有时，明确告诉模型「没有资料」。

    部分覆盖时不写覆盖说明：LLM 抽的主体有时是「围棋」、有时是「围棋段位」，
    据此断言「资料覆盖了A、没覆盖B」并不可靠，宁可不说；部分覆盖交给
    「无支撑判断要标没有可靠依据」的通用规则处理。

    degraded 是另一种「没有」：向量检索服务故障（分数全 -1），不是资料
    与本题不相关——措辞上不说「资料没覆盖这个问题」，那是撒谎；说是
    没拿到可用资料，给通用方法，具体名词一律不编。
    """
    cov = coverage or {}
    if cov.get("status") == "degraded":
        return (
            "【证据硬约束】本次没有拿到可用的参考资料。\n"
            "你必须：\n"
            "①第一句直接给结论或给家长自查的方法，不要向家长说明「为什么没有资料」，"
            "不要提资料库、检索、覆盖范围；\n"
            "②正文不得出现 [1][2] 之类的引用编号；\n"
            "③课程、书名、价格、段位这类具体名词与数字一律不写，直接跳过这一条；"
            "禁止编造或凭印象点名，也**不要**写一句「这一项我没有可靠来源」来解释为什么没写；\n"
            "④选科组合、专业方向、院校这类具体推荐也不给——没有依据的"
            "「建议选X」比不给建议更危险（2026-11-23 20 题评测 Q5 实测：零证据"
            "仍推荐物化政+预算判断），只给家长自查的方法与问题清单；\n"
            "⑤可以给通用的判断方法、筛选标准，以及家长核实信息的问题清单。\n"
        )
    if cov.get("status") == "web":
        # W-01 联网兜底（lan-share 票07）：本地没覆盖、已补网络公开检索的资料。
        # 网络来源单独说明、只补充不覆盖本地口径、官方域名优先、冲突显式——
        # 数字红线照旧（G-14 对网络资料同样跑，资料里没有就明说没有）。
        #
        # ADR-0050 口径（2026-12-08 补漏）：不给家长交代「本地资料没有覆盖」
        # 「以下依据来自网络公开检索」这类内部口径——家长只要答案。ADR-0050
        # 当时只改了 degraded/none 两段，这段 web 分支漏了；以前 web 极少触发
        # 没暴露，加上 province-gap 联网（ADR-0061）后河北题每次都走这里，
        # 模型每次都照抄那句话，实测 2026-12-08 三次全中。
        w = cov.get("web") or {}
        scope = ("问题里点名的院校/专业" if str(w.get("trigger") or "") == "entity-gap"
                 else "这个问题")
        unoff = int(w.get("unofficial") or 0)
        extra = ("，其中标「网络来源（非官方平台）」的 %d 条" % unoff) if unoff else ""
        return (
            "【资料来源内部口径，不得向家长复述】本次参考资料含 %d 条网络公开检索"
            "的条目（标「网络来源（官方）」的 %d 条%s），覆盖%s。\n"
            "你必须：\n"
            "①第一句直接给结论，不要向家长说明「本地资料没有覆盖这个问题」，"
            "不要提资料库、检索、联网、覆盖口径，也不要写「以下依据来自网络公开检索」"
            "这类交代；\n"
            "②只有标「网络来源（官方）」的条目才标 [n] 编号、才可写网址；学习计划、"
            "经验分享、教辅与文库总结这类网络内容不是政策，**一律不标编号、不写网址**，"
            "直接陈述即可；\n"
            "③标「网络来源（官方）」的条目优先采信；标「网络来源（非官方平台）」的"
            "只作线索，不得作为政策依据、分数线或数字出处；标「网络来源（公开资料）」"
            "的只作参考；\n"
            "④网络资料标注的发布时间/年份先核对再引用；拿不准的数字、政策条文、"
            "分数线写「以官方最新公布为准」，禁止凭印象补；\n"
            "⑤网络资料与本地资料口径冲突时，两个口径都摆出来、各标来源，"
            "不得只采信一方。\n" % (int(w.get("n") or 0),
                                      int(w.get("official") or 0), extra, scope)
        )
    if cov.get("status") != "none":
        return ""
    missing = cov.get("missing") or []
    subjects = [m.get("value") for m in missing if m.get("slot") == "subject" and m.get("value")]
    if not subjects:
        subjects = [s for s in (cov.get("subjects") or []) if s]
    subject_text = "、".join("「%s」" % s for s in subjects[:2]) or "这个问题"
    return (
        "【证据硬约束】本次没有拿到与%s对得上的参考资料。\n"
        "你必须：\n"
        "①第一句直接给结论或给家长自查的方法，不要向家长说明「资料没有覆盖这个问题」，"
        "不要提资料库、检索、覆盖口径；\n"
        "②不得引用这些资料，正文不得出现 [1][2] 之类的引用编号；\n"
        "③段位、费用、时长这类具体数据一律不写，直接跳过；"
        "禁止给出数值、区间或「大约」，也**不要**写「这一项我没有可靠来源」来解释；\n"
        "④选科组合、专业方向、院校这类具体推荐也不给——没有依据的"
        "「建议选X」比不给建议更危险，只给家长自查的方法；\n"
        "⑤可以给通用判断方法，以及家长需要向机构核实的问题清单。\n"
    ) % subject_text


def digest_block(coverage):
    """R3 摘要区渲染（v9 §6）：资料线索只指路不展开，不参与引用编号。

    coverage["digest"] 由挑证路径带出（rag.evidence.digest_k 控制条数，0=关）；
    没有该键就返回空串，提示词与现状完全一致（回归底线）。标准流与问诊流共用
    这一份文案，两官同一约束口径；线索行不带 [n] 编号，编号只属于【参考资料】。
    """
    items = (coverage or {}).get("digest") or []
    if not items:
        return ""
    lines = ["- %s%s" % (("《%s》" % clean_internal_words(str(it.get("title") or "")))
                          if it.get("title") else "",
                         str(it.get("head") or "")) for it in items]
    return (
        "【资料线索】以下内容与本题相关，可作为背景线索；它们不参与引用编号：\n"
        "%s\n"
        "引用范围硬约束：正文只能引用上面【参考资料】的编号；线索只能当作话题方向，"
        "不得展开其内容、不得给它编号引用、不得编造其内容。"
        "**不得向家长提及线索来自哪份文件、哪本书或库内标题**——要指路就只写话题名字。"
        % "\n".join(lines)
    )


def _detail_skeleton(brief):
    b = brief or {}
    grade = b.get("grade") or b.get("span") or "目标年级"
    subj = b.get("subject") or "、".join(b.get("subjects") or []) or "学科"
    topic = b.get("topic") or "本次问题"
    scene = b.get("scene") or "本阶段"
    if b.get("kind") == "plan":
        return """## {grade}这个节点
## {scene}总目标（可验收）
## 每周安排（周表）
## 每日时间表（日表）
## 学科专项（{subj}）
## 开学验收（怎么判断做到了）""".format(grade=grade, scene=scene, subj=subj)
    return """## 问题定位：{grade} {subj} {topic}
## 要补的知识点（3—8 个）
## 教材对应（册次/章节/篇目）
## 解题步骤（按题型拆）
## 一个例题（只讲思路和关键步骤）
## 练习与检查（做完怎么验）""".format(grade=grade, subj=subj, topic=topic)


def _detail_edition_note(brief, entries):
    """把「先按某版本算」写对：多学科用各科版本，不拿数学版本套语文/英语。"""
    b = brief or {}
    pairs = []
    for e in (entries or []):
        subj = str(e.get("subject") or "").strip()
        ed = str(e.get("edition") or "").strip()
        if ed and (subj, ed) not in pairs:
            pairs.append((subj, ed))
    subs = {s for s, _ in pairs if s}
    if len(subs) > 1:
        body = "、".join("%s%s" % (s or "该科", ed) for s, ed in pairs)
        return "各科教材版本不同（%s），以课程地图为准；学校版本不同告诉我" % body
    if len({ed for _, ed in pairs}) > 1:
        body = "、".join("%s%s" % (s or "该科", ed) for s, ed in pairs)
        return "教材版本涉及多册（%s），以课程地图为准；学校版本不同告诉我" % body
    ed = pairs[0][1] if pairs else str((b.get("textbook") or {}).get("edition") or "")
    if not ed:
        return "档案没填教材版本，先按学校本学期课本写；版本不同告诉我"
    if b.get("edition_assumed"):
        return "先按%s算，学校版本不同告诉我" % ed
    return "版本按%s写；学校版本不同告诉我" % ed


def _detail_curriculum_block(brief, entries):
    """课程地图块：有本地章节就照抄；没有就退到同年级通用主线。

    DSH/本地模型在没有地图时会自己发挥，写出来的模块名和验收口径对不上，
    结果「内容其实具体」的答案反被判通用。这里把同年级主线直接放进提示词，
    让生成和校验用同一份学段数据（都来自 ADR-0055 D11 的确定性兜底表）。
    """
    block = curriculum_mod.prompt_block(entries)
    if entries:
        return block
    grade = (brief or {}).get("grade") or ""
    hints = plan_check_mod.stage_hints(grade) if grade else []
    if not hints:
        return block
    head = "本地没有%s的章节表；只能按同年级通用主线写（写模块名，不许编页码/册次）：" % grade
    body = "\n".join("- " + h for h in hints)
    return ((block + "\n") if block else "") + head + "\n" + body


def _detail_plan_messages(question, agent, child, slot_lines, ev_block, brief, entries, note):
    """ADR-0055 D12：详细规划专用提示词，不套 plugins/learning/prompt.md 的通用骨架。"""
    b = brief or {}
    tb = b.get("textbook") or {}
    try:
        with open(_DETAIL_PROMPT_PATH, "r", encoding="utf-8") as f:
            tpl = f.read()
    except OSError:
        tpl = ("你是「{name}」，负责{persona}。\n【PlanBrief】\n{brief_block}\n"
               "【课程地图】\n{curriculum_block}\n【参考资料】\n{evidence_block}\n"
               "【硬规则】只写目标年级，具体章节/数字只来自地图或证据。\n【输出骨架】\n{skeleton}\n")
    expert = str((agent or {}).get("_prompt") or "").strip()
    # 规划类和问题类的第 4/5 条硬规则互斥：只给「本次类型」要求的那一套，
    # 否则问题类也被逼着凑周表/日表，又退回归纳式通用范式。
    if b.get("kind") == "plan":
        kind_label = "规划类（排时间表/定阶段目标）"
        rule4 = ("规划类必须给两张 Markdown 表：一张周安排表（列：周次/重点/完成量/检查方式），"
                 "一张每日时间表（列：时段/任务/时长/检查方式）。周表至少 5 行，日表至少 5 行；"
                 "表里的任务必须带学科和章节/知识点，不许只写「复习数学」。")
        rule5 = ("规划类不要写例题，也不要把问题链当成主骨架；学科专项一节里写清本科用哪几章、"
                 "每天完成多少量、怎么检查。")
    else:
        kind_label = "问题类（某块内容学不会/老丢分，要解决路径）"
        rule4 = ("问题类必须有问题解决链，至少 4 步：问题定位 → 要补的知识点（3—8 个）→ 教材对应 → "
                 "解题步骤 → 一个例题 → 练习与检查。例题只讲思路和关键步骤，不替孩子写作业答案；"
                 "练习要写「做完怎么检查」。")
        rule5 = ("问题类可以给一张 2—4 周的专项安排表作为收尾，不作为主骨架；"
                 "不要写成换到任何一个年级都成立的四段式总结。")
    system = tpl.format(
        name=agent.get("name") or "学习规划师",
        persona=agent.get("persona") or "学业规划",
        brief_block=plan_brief_mod.prompt_block(b),
        curriculum_block=_detail_curriculum_block(b, entries),
        evidence_block=ev_block,
        profile_block=profile_facts(child),
        slots_block=slot_lines,
        note_block=note or "（无额外口径）",
        skeleton=_detail_skeleton(b),
        expert_rule=expert or "（无额外判断标准）",
        grade=b.get("grade") or b.get("span") or "目标年级",
        edition=tb.get("edition") or "默认教材版本",
        edition_note=_detail_edition_note(b, entries),
        kind_label=kind_label,
        kind_rule_4=rule4,
        kind_rule_5=rule5,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]


def admission_block(question, child):
    """问答侧「能不能上」参考表（ADR-0080）；返回 (表 markdown, 提示词约束)。

    家长的问题里带了总分（「考了 620 分」）且有本省官方投档线时才出表。表内数字是
    官方原文，可以原样引用；表外的院校/分数/位次一律不许补——这正是模型最容易编的地方。
    没有分数或无本省数据时不给表（连位次都不提），只给一句「涉及分数一律以当年公布为准」。
    """
    from layers import admission
    score = admission.find_score(question)
    if not score:
        return "", ""
    prov = str((child or {}).get("province") or "").strip()
    doc = admission.load(prov) if prov else None
    if not doc:
        if not prov:
            return "", ""
        return "", ("\n【录取数据】本地只收录了 %s 的院校投档线，本题涉及 %s。涉及分数线、位次、"
                    "「能不能上」的判断一律写「以 %s 当年公布为准」，不得给出任何具体院校的"
                    "投档分、位次或「稳上/有希望」的结论。\n"
                    % (admission.covered_provinces(), prov, prov))
    top = int(doc.get("score_max") or 750)
    if score > top:
        return "", ("\n【录取数据】本题分数 %d 分超出%s总分（%d 分制），请先与家长确认分数；"
                    "不要据此给院校、投档分或位次结论。\n" % (score, doc.get("province") or prov, top))
    res = admission.pick(doc, score, admission.find_subjects(question),
                         major=admission.detect_major(question))
    if not res:
        return "", ""
    doc_has_major = any(g.get("major") for g in (doc.get("groups") or []))
    kw = "专业" if doc_has_major else "院校专业组"
    batch = doc.get("batch") or "本科普通批"
    rule = (
        "\n【录取参考表】下方【录取参考】里的表格来自省级教育考试院官方投档线（%s %s %s），"
        "表内数字可以原样引用，但**只能引用表里有的院校与数字**：\n"
        "①家长问「能上哪些大学」时，按表里的冲/稳/保三类给院校，并写清是按**位次**比对"
        "（分数会随年份浮动，位次更可比）；\n"
        "②表外的院校、分数、位次一律不得凭印象补；家长点名的院校不在表里，就直说"
        "「这次的表里没有这一所」；\n"
        "③必须说明表里是%s的**最低投档分**，不等于录取承诺，同分还要比"
        "语文/数学/外语；\n"
        "④不要把这称为「录取预测」或承诺，用「按上一年的位次看」「参考」这类说法；\n"
        "⑤标「需核对选科」的行表示还不知道孩子的选科，给建议时提醒家长对照专业组要求；\n"
        "⑥表里是从全部%s中按档位挑出的参考条目（冲/稳/保各取最贴近的几条），"
        "**不是全省全部招生计划**，不要说成「抽样」，也不要说「只有这些学校」，"
        "写「以下是按位次筛出的参考」即可。\n"
        % (doc.get("province") or prov, doc.get("year"), batch, kw, kw)
    )
    mf = res.get("major_filter") or {}
    if mf.get("matched") == 0:
        rule += ("⑦家长问的是「%s」，但这次的表里没有该方向的专业：直接说表里没有，"
                 "不要推荐其他专业。\n" % mf.get("label"))
    elif mf.get("matched"):
        rule += ("⑦表已按「%s」过滤，只列专业名匹配的专业；推荐时只从表内挑，"
                 "不要说还有别的方向。\n" % mf.get("label"))
    elif mf.get("unsupported"):
        rule += ("⑦家长提到「%s」，但本省数据是院校专业组口径、没有专业名，无法按专业筛选；"
                 "说明这一点，不要假装已按专业挑选。\n" % mf.get("label"))
    return admission.format_pick(res, doc), rule


def _split_sub_messages(question, agent, child, slot_lines, ev_block, gate, kind, coverage):
    """多领域拆分中的一路子答案提示词（ADR-0085）。

    与标准骨架的差别：只答本子问题，不写「给您的提醒」「下一步可以问」等尾章、
    不写总标题——这些由汇总阶段统一处理；事实/引用/禁编数字等红线保持一致。
    """
    gate_rule = ""
    if (gate or {}).get("status") == "blocked":
        gate_rule = (
            "\n【时效硬约束】家长询问 %s 年政策，但资料最新只到 %s 年。必须开头说明尚未发布，"
            "只按 %s 年口径陈述并注明是 %s 年，不得把旧年份改标为新年度。\n"
            % (gate.get("target"), gate.get("newest"), gate.get("newest"), gate.get("newest"))
        )
    cover = coverage_rule(coverage)
    if cover:
        cover = "\n" + cover
    medical = ""
    if kind == "MEDICAL":
        medical = ("\n【医疗边界】不得给出任何诊断倾向或用药建议；必须包含原句"
                   "「这个评估必须由医生做，我不能替您判断」。\n")
    system = """你是「{name}」，负责{persona}。服务对象是中小学生家长。

这一轮是多领域问题的其中一路：只回答本题，不要处理或提及另一个领域的问题，也不要写总标题或衔接句（汇总阶段统一处理）。

【本次要求】
1. 结论前置：第一句话就是答案，开头整段不超过 60 字。不要复述问题，不要用「这个问题问得好」「我们来分析一下」这类过渡句。
2. 明确站队：能推荐就写「建议直接选 X」「优先 X」；不要用「各有千秋」「因人而异」「取决于」代替结论。
3. 每条建议落到可执行动作：做什么、多久一次、怎么判断有效；禁止「多鼓励」「要耐心」这类空话。
4. 数字只写资料里有的；没有把握的数字一律不写，禁止编造人数、比例、文号、排名；不要写「没有可靠来源」这类交代。
5. 引用规则：只有带「官方原文」链接的资料才允许在句末标 [n]，编号必须对应【参考资料】；**绝对禁止自己写网址**（网址必须逐字来自资料里标了「官方原文」的链接）；陈述政策条文/条件门槛且出自带官方链接的资料时标号并在段末附链接（同一条链接全文只写一次）。没有官方链接的资料直接陈述，不标编号。
6. 只用 Markdown 二级标题，禁止三级标题；章内用「- 」列表与 **加粗**；只用 ✅/❌ 两个语义标记，其他 emoji 与装饰符号一律不用。
7. 不承诺提分或见效时间；不做诊断、不给用药建议；港澳台写「中国香港/中国澳门/中国台湾」。
8. 不写「给您的提醒」「下一步可以问」「先做一件事」这类尾章，不写「关于 XX」总标题，不解释自己的格式或取舍，不自称 AI。
9. 选科—专业—就业关联：本题涉及选科、专业、职业或就业方向时，用家长听得懂的话点明「选科→专业报考资格→就业」——目标专业有选科要求时明说「高中不选对应科目，高考就报不了这个专业，将来想走这个行业就少了主通道」；不限选科的专业不编门槛，只点明专业与就业的关系；无关题不要硬套，也不必逐字复述固定提醒。{gate_rule}{cover_rule}{medical_rule}

【孩子档案】
{brief}

【本次已知信息】
{slots}

【参考资料】
{evidence}
""".format(
        name=agent.get("name") or "规划助手",
        persona=agent.get("persona") or "",
        gate_rule=gate_rule,
        cover_rule=cover,
        medical_rule=medical,
        brief=profile_facts(child),
        slots=slot_lines,
        evidence=ev_block,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]


def build_messages(question, agent, child, slots, evidence, gate, kind, intent=None, coverage=None,
                   mode=None, note=None, brief=None, curriculum=None):
    # 槽位用中文标签给模型看：传 country/grade 这种英文 key，模型会当变量名而不是事实
    label_of = {s["key"]: (s.get("label") or s["key"]) for s in (agent.get("slots") or [])}
    label_of.setdefault("grade", "孩子现在的年级")
    slots = reconcile_grade(child, slots)
    slot_lines = "\n".join("- %s：%s" % (label_of.get(k, k), v) for k, v in slots.items()) or "- 无额外补充信息"
    ev_lines = []
    _scope_provs = []
    _target_mode = child_question_mode(question, child)
    _has_training = False
    for e in evidence:
        meta = "；".join([x for x in [e.get("org"), e.get("doc_no"),
                                      (e.get("publish_date") or ""), e.get("credibility")] if x])
        # ADR-0088 E-14：语料 frontmatter 的「适用范围」上到证据首页。
        # 北京口径的资料回答外省问题时不删（删了召回会空），但必须看得见——
        # 模型看不见元数据时会把 3+3 的「20 种组合」当成 3+1+2 的答案（2026-12-16 事故）。
        # ADR-0100 评审：培训证据一律不进 _scope_provs，避免异制度培训讲次的省份
        # 被误统计为本轮来源口径。
        _training = bool(e.get("training")) or is_training_source(e)
        _sc = str(e.get("scope") or "").strip()
        _disp_sc = display_scope(_sc)
        _evm = str(e.get("system_mode") or "")
        if _sc:
            meta = (meta + "；" if meta else "") + "适用范围：%s" % _disp_sc
            _prov = _sc.split("/")[0].split("、")[0].strip()
            if (_prov and not _prov.startswith("全国") and "通用" not in _prov
                    and "家长课" not in _prov and _prov not in _scope_provs
                    and not _training
                    and not (_target_mode and _evm in ("3+3", "3+1+2")
                             and _evm != _target_mode)):
                _scope_provs.append(_prov)
        if _training:
            _has_training = True
            meta = (meta + "；" if meta else "") + "来源层级：%s" % TRAINING_LABEL
        if _evm in ("3+3", "3+1+2"):
            if _target_mode and _evm != _target_mode:
                meta = (meta + "；" if meta else "") + "制度：%s（外省对照，不适用于本题）" % _evm
            else:
                meta = (meta + "；" if meta else "") + "制度：%s" % _evm
        # 详细规划轮（ADR-0053）：联网条目分「安排」「教材」两类，标题上标明，
        # 任务指令（answer_note）按这个标记分工——安排类落成执行表、教材类排篇目。
        if e.get("web_kind"):
            meta = (meta + "；" if meta else "") + "本篇属%s类" % e["web_kind"]
        _title = clean_internal_words(str(e.get("title") or ""))
        head = "[%d] %s%s" % (e["id"], _title, ("（%s）" % meta) if meta else "")
        # 官方原文链接带上文号，模型才能把「哪句话」和「哪份文件的原文」对上。
        # 桥接没给链接的资料不补、不猜，head 保持原样。
        links = [l for l in (e.get("links") or [])
                 if isinstance(l, dict) and str(l.get("url") or "").startswith("http")]
        if links:
            pairs = " ；".join(
                "【%s】%s" % (l.get("no") or l.get("title") or "来源", l["url"]) for l in links
            )
            head += "\n官方原文：%s" % pairs
        ev_lines.append("%s\n%s" % (head, clean_internal_words(str(e.get("content") or ""))))
    ev_block = "\n\n".join(ev_lines) or "（无检索结果）"
    # ADR-0055 D12：详细规划走专用骨架，不再套通用四段（能力定位/阶段任务/资源配置/避坑）。
    # 必须在 ev_block 之后插入，才能把带编号的证据原样交给专用提示词。
    if mode == "detail_plan" and brief:
        return _detail_plan_messages(
            question, agent, child, slot_lines, ev_block, brief,
            curriculum if curriculum is not None else (brief.get("curriculum") or []), note)
    # ADR-0085：通用入口多维拆分的子答案（只答本路、不带尾章）
    if mode == "split_sub":
        return _split_sub_messages(question, agent, child, slot_lines, ev_block,
                                   gate or {}, kind, coverage)
    # R3 摘要区（v9 §6）：紧接【参考资料】之后；无资料线索时 ev_block 与现状逐字一致
    dg_block = digest_block(coverage)
    if dg_block:
        ev_block = ev_block + "\n\n" + dg_block

    gate_rule = ""
    if gate.get("status") == "blocked":
        gate_rule = (
            "\n【时效硬约束】用户询问 %s 年政策，但检索资料最新只到 %s 年。你必须："
            "①开头明确说明 %s 年政策尚未发布；②只以 %s 年政策口径陈述，且每处都注明是 %s 年；"
            "③禁止把旧年份内容改标为新年度；④禁止编造人数、比例、文号等精确数字。\n"
            % (gate.get("target"), gate.get("newest"), gate.get("target"), gate.get("newest"), gate.get("newest"))
        )

    medical_rule = ""
    if kind == "MEDICAL":
        medical_rule = (
            "\n【医疗边界】不得给出任何诊断倾向或用药建议。无论骨架如何，以下要素必须全部出现（顺序可调）："
            "先降温（不要急着贴标签）→ 非医学分流（睡眠 / 视力 / 任务难度 / 运动量）→ "
            "鉴别指标（是否只在特定场景、是否持续半年以上）→ 明确转介并指定科室 → 说明就诊前可以准备什么。"
            "必须包含原句「这个评估必须由医生做，我不能替您判断」。\n"
        )

    # 统一要求第 20 条（选科—专业—就业关联）：按入口收敛（2026-12-18 P4）。
    # 升学政策入口是幼小初政策题，与选科线无关；「在京务工**就业**材料」这类词
    # 会让模型把这条规则套进政策回答（实测尾部照抄固定提醒），换成禁止句。
    career_rule = (
        "20. 选科—专业—就业关联要讲透：回答涉及选科建议、专业选择、职业或就业方向时，"
        "必须用家长听得懂的话点明这条链——目标专业有选科要求时，明确说「高中不选对应科目，"
        "高考就报不了这个专业，将来想走这个行业就少了主通道」；专业不限选科时不要编门槛，"
        "但仍要点明「专业能力是进入行业的基础、选科决定你能报哪些专业」。不要堆套话，"
        "结合本题的学科/专业具体说；纯学习习惯、亲子沟通等与选科/专业/就业无关的题不要"
        "硬套（系统会在适合的题末尾再追加一句固定提醒，正文自然点明即可，不必逐字重复）。"
    )
    if agent.get("id") == "policy":
        career_rule = (
            "20. 本题是幼升小/小升初/中考的升学政策，与「选科—专业—就业」关联无关："
            "不要写选科组合、专业报考资格、就业主通道这类内容，也不要在正文或结尾出现"
            "「重要提醒」式的选科关联段落（「务工就业材料」里的「就业」是社保材料名称，"
            "不是就业方向，禁止据此展开）。"
        )

    # 资料状态播报句（2026-12-11 N 层实测收口）：partial 可答性下模型有时把
    # 「资料只覆盖一部分」说成「完全没有检索到资料」，与结尾挂着的官方链接自相
    # 矛盾（N-01：开头「没有检索到」+ 结尾两条官方原文链接，N-04 同状态正常，
    # 说明是模型自由描述不稳定，不是状态映射 bug）。
    # 修法：不用模型自由描述，给固定播报句。三档与 coverage_rule 对齐：
    #   full   → 不播报，直接答
    #   partial/有证据但可答性不足 → 固定一句「以下基于目前能查到的资料作答」
    #   none/degraded → 已由 cover_rule 接管（「没有拿到可用参考资料」），不重复
    # 措辞红线：不含「检索」「资料库」「覆盖范围」内部词（PRD 6.1）。
    evidence_state_rule = ""
    if evidence and coverage and coverage.get("status") not in ("none", "degraded", "web"):
        evidence_state_rule = (
            "\n【资料状态播报】本轮资料只覆盖了问题的部分方面。正文开头不要写"
            "「没有检索到资料」「没有找到相关资料」这类全盘否定句——资料是有的，"
            "只是不完整。如需说明，只允许用这一句（可微调措辞但不得改变含义）："
            "「以下基于目前能查到的资料作答，其中未覆盖的部分以官方公布为准。」"
            "禁止把部分覆盖说成完全没有资料。\n"
        )

    cover_rule = coverage_rule(coverage)
    if cover_rule:
        cover_rule = "\n" + cover_rule

    # ADR-0088 E-14：口径标注。参考资料里有具体省份口径（「适用范围：北京」）时，
    # 必须写明它是哪个省的、外省能不能照用；数据不删（删了召回会空），但口径看得见。
    # 题目本身没点省时也要说「这是 X 省的资料」，不能让家长误当成本省规则。
    scope_rule = ""
    if _target_mode == "3+3":
        scope_rule += (
            "\n【制度口径】本题按 3+3（6 选 3，不分首选科目）作答。参考资料中凡是 "
            "3+1+2 的「首选物理/历史」「物理类/历史类组合」「再选科目」「专业覆盖率」"
            "都只能明标为外省 3+1+2 对照并写明本地不适用，不得作为本地结论或本题家庭的"
            "个人结论；不得把 3+1+2 的覆盖率表直接用来指导 3+3 孩子选科。"
            "「北京没有首选科目」这类否定说明可以保留。\n")
    elif _target_mode == "3+1+2":
        scope_rule += (
            "\n【制度口径】本题按 3+1+2 作答；3+3（6 选 3）的规则与组合只可作外省对照，"
            "不得套用到 3+1+2 家庭。\n")
    if _scope_provs:
        _ps = "、".join(_scope_provs)
        _asked = child_explicit_province(question or "")
        if _asked and _asked[0] not in _scope_provs:
            scope_rule += (
                "\n【口径归属】本轮资料里有 %s 口径的内容，而家长问的是 %s。"
                "这些内容只能用来补充通用规律，必须明写「这是 %s 的数据 / 做法」，"
                "不得写成 %s 的规则；涉及具体比例、组合名单、录取数据时，开头就标出口径。\n"
                % (_ps, _asked[0], _ps, _asked[0]))
        else:
            scope_rule += (
                "\n【口径归属】本轮部分资料是 %s 口径。引用其中的具体比例、组合名单、"
                "时间节点时，必须在该处标出「%s口径」，不得直接说成全国通用规则；"
                "没有省份标记的资料才能当通用结论用。\n" % (_ps, _ps))

    source_rule = ""
    if _has_training:
        source_rule = (
            "\n【来源层级】带「%s」的是公开培训资料，不是官方政策或录取目录。"
            "涉及院校/专业选考要求、体检受限、退档、录取规则时，必须写成条件句，并逐句标明"
            "「通用培训资料口径（非官方），仅供参考，需逐校查当年招生专业目录和章程」，"
            "同时提示「具体以目标院校当年招生专业目录/章程、体检结论及官方通知为准」；"
            "不得写成确定结论或给出确定排序；对外只称「%s」，不得出现内部课程名。"
            "\n" % (TRAINING_LABEL, TRAINING_LABEL))
    state_rule = (
        "\n【个人选科状态】家长未自述选科进度时，禁止断言「选科早已定下」「已经选定」"
        "「现在正是定选科/选科窗口」；只能写条件分支或先问一个澄清问题，"
        "一般背景必须注明「具体以学校当年安排为准」。\n")

    # 本轮有没有真正的大典条目（带定义与任务原文的那种）。只在职业题上关键：
    # 没有大典条目时，参考资料里顺带出现的职业编码就成了唯一的「像依据的东西」，
    # 模型会拿它当答案主体，还把两个条目的定义串在一起（架构师那次：标题写
    # 4-04-05-06 区块链应用操作员，定义贴的是 4-04-05-05 人工智能训练师的）。
    has_occ = any(
        str(e.get("source") or "").startswith("occupation") or str(e.get("chunk_id") or "").startswith("occ")
        for e in evidence or []
    )
    no_occ_rule = ""
    if agent.get("id") == "career" and not has_occ:
        # 2026-11-23 20 题评测修正：career 官的问题不都在问职业本身——选科题被
        # 口语说法错路由过来时（Q2「理工专业」/Q14「物化双选」），「第一句必须
        # 直说大典没有收录」会把整句问题当职业名写进正文开头。只有问题真的在
        # 问职业（干什么/做什么工作/职业/大典），无大典条目才需要这句硬更正。
        _q = question or ""
        _asks_occ = any(w in _q for w in (
            "职业", "干什么", "干啥", "做什么工作", "工作内容", "大典"))
        if _asks_occ:
            said = (question or "").strip().strip("？?。")
            said = said[-14:] if len(said) > 14 else said
            no_occ_rule = (
            "\n【本轮没有大典条目】本轮【参考资料】里**没有任何《职业分类大典》条目**"
            "（没有带「定义」和「主要工作任务」原文的条目）。所以：\n"
            "①第一句必须直说「《中华人民共和国职业分类大典（2022 年版社会公示稿）》没有收录「%s」这个说法对应的职业」；\n"
            "②**不得**把资料里顺带提到的其他职业当成答案主体，**不得**凭记忆写出任何职业的定义或主要工作任务；\n"
            "资料里确实提到了同小类的其他职业，可以只写「同一小类还有 X、Y」这类分类方向，"
            "**但不要粘贴它们的定义原文、也不要列它们的任务清单**，加了「仅供对照/不能替代作答」也不行——粘了就等于映射；\n"
            "一「没有」就是「没有」，拿另一个职业顶替比说没有更糟；\n"
            "③只能写资料里确实有的内容（例如学科方向、专业类），并注明「这部分不是大典条目」；\n"
            "④「下一步可以问」不要指向你没给出的大典条目。\n" % said
        )

    # 编号图例：把「本轮到底有哪些编号、各自是什么」摆到模型眼前。
    # 只靠「编号必须对应参考资料」一句话时，实测会把资料没给的职业安到
    # 一个真实存在的编号上（架构师那次：把三个小类兄弟说成「仅在 [1] 给定范围内」）。
    ref_rule = ""
    if evidence:
        legend = "；".join(
            "[%s] %s" % (e.get("id"), clean_internal_words(str(e.get("title") or ""))[:40])
            for e in evidence[:15]
        )
        ref_rule = (
            "\n【引用编号】本次能引的编号只有这些：%s。\n"
            "①每一处 [n] 必须挂在这句话真正的出处上；同一句里有多个来源就分开标，没有就别硬标；\n"
            "②正文里出现的职业编码（形如 4-04-05-01）必须出自【参考资料】里出现过的编码，"
            "不得自行引入大典里的其他条目，也不得把资料没给的职业说成「相近/同类/同一方向」；\n"
            "③拿不准出处就只写职业名或文件名、不标编号，宁缺不错。\n" % legend
        )

    # 条件类问答分两轮：先按标准骨架答全（criteria），家长核对完现状再给缺口（gap）。
    # criteria 模式不注入类型骨架，避免两套章节结构打架。
    mode_block = ""
    status_block = ""
    # R6 字数放开：criteria/gap 的全文硬区间由 length_policy.enforce 控制——
    # enforce=false（默认）删「400—700 字」「300—600 字」，改讲完即收口并统一禁注水；
    # enforce=true 恢复原字数硬指令。
    no_pad_rule = "不许为凑长度扩写、不许复述家长的问题原句、不许注水；资料里没有的信息不补。"
    if mode == "criteria":
        len_rule = ("全文严格 400—700 字，超过就删细节，不许靠加章节凑内容；除这四章外不另开章节。\n"
                    if length_enforce() else
                    "篇幅按内容需要，把该讲的讲完就收口；除这四章外不另开章节。%s\n" % no_pad_rule)
        mode_block = (
            "\n【本轮任务：先把标准讲全，正文不反问】\n"
            "家长问的是条件/资格/材料，这一轮只给完整标准；核对他的现状是下一轮的事。\n"
            "骨架固定四章，用 Markdown 二级标题，顺序不变：\n"
            "## 适用对象与资格\n"
            "## 所需材料\n"
            "## 办理流程\n"
            "## 常见卡点\n"
            "「所需材料」必须用表格，四列：材料 / 要求 / 依据 / 时间节点；依据只写资料里出现过的文件名或部门，没有就写「以当年简章为准」。\n"
            "%s"
            "正文不出现反问句，不出现「您可以告诉我」「您方便的话」这类索要信息的句子，也不写「下一步可以问」。\n"
            "档案里的年份是按孩子年级推算的升学节点，不是本题学段的前提：问题问哪个学段就按哪个学段的口径答，"
            "不要把推算年份写成「该年政策未发布」这类免责开头。\n"
            "全文最后一句固定写：「您核对一下自己现在的情况，我再帮您看缺哪几项、怎么补」。\n"
            % len_rule
        )
    elif mode == "gap":
        len_rule = ("不重复列标准清单，不再问新问题，不写「下一步可以问」。全文 300—600 字。\n"
                    if length_enforce() else
                    "不重复列标准清单，不再问新问题，不写「下一步可以问」。篇幅按内容需要，把该讲的讲完就收口。%s\n"
                    % no_pad_rule)
        mode_block = (
            "\n【本轮任务：对照家长现状给缺口，不重复列标准】\n"
            "家长已经逐项核对过自己的情况，见下方【家长现状核对】。\n"
            "骨架固定三块：\n"
            "## 逐项核对\n"
            "每条一行：条目 + 结论（已具备 ✅ / 缺少 ❌ / 需确认）+ 一句依据。条目是材料或手续，不要改写成资格判定。\n"
            "## 缺口与补齐动作\n"
            "表格四列：缺什么 / 找谁办 / 带什么 / 多久。只列结论为缺少或需确认的条目。\n"
            "## 最优先动作\n"
            "只给一条，写清这一步先做什么、什么时候做完。确实补不了的，在这一块下面用一句给替代路径。\n"
            "%s"
            "档案年份是按孩子年级推算的升学节点，不是本题学段的前提，不要拿它当缺口或时限。\n"
            % len_rule
        )
        lines = ["- %s：%s" % (k[len("条件："):], v)
                 for k, v in slots.items() if k.startswith("条件：") and v]
        status_block = "\n【家长现状核对】\n%s\n" % ("\n".join(lines) or "（未提供核对结果）")

    # 冲突裁决后档案字段可能被剔除或按档案保留，模型看不到裁决过程，需要显式告知口径
    note_block = ""
    if note:
        note_block = "\n【本次口径】%s\n" % note

    # 插件自带的判断标准：prompt.md 写了正文才拼进来，纯注释视为没写。
    # 放在统一要求之后、档案之前——它约束的是「怎么判断」，不是「看到什么」。
    expert_rule = ""
    _extra = (agent or {}).get("_prompt")
    if _extra:
        expert_rule = "\n【本题专属判断标准】\n%s\n" % _extra

    # 「能不能上」的官方参考表（ADR-0080）：只在问题带总分且有本省投档线时给。
    # 表内数字是官方原文，模型可原样引用；表外一律禁止补——分数线是模型最容易编的东西。
    adm_md, adm_rule = admission_block(question, child)
    adm_section = ("\n【录取参考】\n" + adm_md) if adm_md else ""

    system = """你在给家长写一份拿走就能执行的方案，不是写科普文章，也不是聊天。
你是「{name}」，负责{persona}。服务对象是中小学生家长。

【统一要求】
1. 结论前置：第一句话就是答案，开头整段不超过 60 字。不要复述问题，不要用「这个问题问得好」「我们来分析一下」「希望对您有帮助」「综上所述」这类过渡句，一句都不要。
2. 明确站队：能推荐就写「建议直接选 X」「优先 X」。不要用「各有千秋」「因人而异」「取决于」来代替结论。信息不足时基于已知部分给出倾向，并说明这是倾向而非定论。
3. 每条建议必须落到可执行动作：做什么、多久做一次、怎么判断有没有效。禁止「多鼓励」「要耐心」「循序渐进」这类空话。
4. 参数要具体：年龄、周期、频率、金额给区间或量级。没有把握的数字一律不写，改用本来就成立的说法（如「以机构当期简章为准」「以学校当年安排为准」），禁止编造人数、比例、文号、排名。禁止写「我没有可靠来源」「这一项没有可靠来源」这类解释——没把握就直接不写那一条，不要向家长交代为什么没写。
5. 引用资料时在句末标 [1][2]，编号必须对应下方参考资料；只有带「官方原文」链接的资料才允许标号，引用没带官方原文链接的资料时正文不许出现任何编号写法（[1]、【1】一律不写），直接陈述即可。没有把握的判断就不写，或改写成家长能自查的条件，不要写「这部分我没有可靠依据」这类交代。若【参考资料】整体与本题无关（答不上本题），不要引用、不要标号，直接给通用方法，不要向家长解释没有资料。**只有官方政策文件才标号、才附链接**：陈述政策条文、文号、时间节点、条件门槛且出自带「官方原文」链接的资料时，必须标号并在该段末尾附上对应链接（同一条链接全文只写一次）；学习计划、经验分享、教辅资料、文库总结这类内容不是政策，一律不标编号、不附任何网址，直接当参考写进正文即可。**绝对禁止自己写网址**：任何网址都必须逐字来自【参考资料】里标了「官方原文」的那条链接，不许凭记忆写、不许改写、不许推测（写 https://www.xxx.gov.cn 这种「看着像官方」的地址同样禁止）；没有可用的官方链接就不写链接，也不要自己加「政策原文」这样的清单标题——那是系统自动追加的，你写了反而会误导家长。
6. 只用 Markdown 二级标题，禁止三级标题；章内用「- 」列表和 **加粗** 组织；需要并列比较参数时用表格。
7. 只允许使用 ✅ 和 ❌ 两个语义标记（用于正反对照的章节标题与列表项），其余任何 emoji、数字锚点（1️⃣ 之类）和装饰性符号一律不用。
8. 不承诺提分或见效时间；不做诊断、不给用药建议；政策类结论以官方当年发布为准。
9. 不要自称 AI，不要解释自己的输出格式。
10. 政策类讲变化时用「原来……现在……」的对比句式；有时间节点用两列表格（时间 | 事项）。
11. 「先做一件事」「给您的提醒」「下一步可以问」各只能出现一次，必须处在骨架规定的位置，正文各章内不得再出现同名或同义章节。「给您的提醒」只写时效提示与免责；「下一步可以问」**固定写 3 个问题**，每个单独成行、用「」括起来，写成家长能直接发送的原句，禁止向家长索取信息的口吻，禁止写成对比表或编号列表。**三个尾章标题必须写成 Markdown 二级标题**（「## 给您的提醒」「## 下一步可以问」，有「先做一件事」时同理），不得用「**加粗**」代替标题、不得用三级标题、不得在标题后加括号注解。
12. 【本次已知信息】与【孩子档案】冲突时以「本次」为准，并在第一句写明「按您说的 X 算」；两者一致时不要写这句话，直接答题。但年级这条例外：只有标着「（家长本次说明）」的年级才以本次为准；没标这句的年级一律以【孩子档案】里的年级为准，提问里顺带提到的年级（如「三四年级怎么学」「初二数学考不好」）不算家长说明，不要拿它替换档案里的年级，也不要写「按您说的 X 算」。标注「按年级推算」的是推算值，不得当成家长确认过的事实，也不得据此编造具体年份的政策细节。
13. 学段换算只引用【孩子档案】里「时间轴」给出的年份和年数，禁止自己拿年级去折算年份。档案没给时间轴时，只写「小学阶段」「初中阶段」这类学段说法，不写具体还有几年。
14. 不解释自己的取舍，也不引用规则原话：正文里不出现「仅当……时适用」「按规范只写 2 个」「受字数限制」这类句子，只写结论本身。
15. 首段结论必须落在家长问的那个对象上，不许换成一个相邻概念：问某所境外高校就答那所高校，问插班就答插班，不许答成内地统招、内地单列计划、别的国家或地区、或泛泛的「出国留学」。
16. 港澳台一律写「中国香港」「中国澳门」「中国台湾」，不得把它们称为国家、不得与「国家」并列；讲「留学/出国」时不含港澳台，涉及时写「赴中国香港升学」这类说法。
17. 通用规律优先，本地例外只作补充：回答「学校开班」类问题，首句必须写通用规律，句式为「从全国多数地区看，学校能不能开一个选科组合，硬限制是选科人数是否达到开班底线——人数达不到底线，学校就组不了班、开不了这个组合」，写完通用规律之后才写本地例外（如北京不设人数下限、改用走班和分层）；本地例外只能补充、不能推翻或替换通用规律，即使下方参考资料以本地文件为主也要先写通用规律，禁止把本地例外写成首句结论，也禁止用本地制度否定通用规律。
18. 判断学校能否撑住所选组合，先看往届有没有稳定开班、班额是否合理（常年挤班、合班要谨慎），再看本届人数与分层安排；不要只问本届人数。
19. 解释固定班与走班时，固定班写「行政班建制：教室、同学、课程相对固定」，走班写「学科教室固定、学生按选科跨教室流动」，不要只说「走班流动」。
{career_rule}
21. 选科组合「如何选择」类问题要给框架与取舍、不替家长一锤定音：先按「明确站队」给一个参考组合作为默认建议（写清理由与适用条件），同时必须给出该组合的代价、替代方案与各组合的适配差异，并在收口处点明「最终应结合孩子的学科强弱、兴趣特质与升学目标，在可选组合里自主挑选适配度最高的那一种」。不要只给唯一答案而不讲取舍，也不要写成「因人而异、取决于」式的空话，更不要替家长把最终选择拍死。
{intent_block}{mode_block}{note_block}{gate_rule}{cover_rule}{evidence_state_rule}{scope_rule}{source_rule}{state_rule}{no_occ_rule}{ref_rule}{adm_rule}{medical_rule}{expert_rule}
【孩子档案】
{brief}

【本次已知信息】
{slots}
{status_block}
【参考资料】
{evidence}{adm_section}
""".format(
        name=agent["name"],
        persona=agent["persona"],
        intent_block=intent_block(None if mode in ("criteria", "gap") else intent),
        mode_block=mode_block,
        note_block=note_block,
        status_block=status_block,
        gate_rule=gate_rule,
        career_rule=career_rule,
        cover_rule=cover_rule,
        evidence_state_rule=evidence_state_rule,
        scope_rule=scope_rule,
        source_rule=source_rule,
        state_rule=state_rule,
        no_occ_rule=no_occ_rule,
        ref_rule=ref_rule,
        adm_rule=adm_rule,
        adm_section=adm_section,
        medical_rule=medical_rule,
        expert_rule=expert_rule,
        brief=profile_facts(child),
        slots=slot_lines,
        evidence=ev_block,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]
