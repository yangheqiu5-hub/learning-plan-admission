# -*- coding: utf-8 -*-
"""调度 · 由意图决定谁来回答。

两种口径（config routing.mode）：
- rule（默认，旧口径）：词根最长命中优先，未命中再问模型，最后落 general 兜底；
- llm（ADR-0051）：模型先判领域归属，判不出来或调用失败才回落词根，最后 general。
  起因：词根把「长度」当「领域强度」——「寒假语文学习规划时间表」里的形态词
  「时间表」(3 字，general) 压过主题词「语文」(2 字，learning)，专业题被兜底专家抢走。
  形态词对领域零辨识力，长度不成立，故改由模型判主诉落在哪个领域。

插件从 plugins/ 目录发现，config 只做兜底，加新智能体不需要改这里。
"""
import re
import threading

import qclog
from core.llm import _complete_with, _intent_model, llm_complete, llm_ready
from core.plugins import load_experts
# 制度语汇表与时效闸门共用同一张（layers/rag.py）：「这句话在问规则」的判据只有一份，
# 两处判法不一致就会出现「路由对但闸门漏」或反过来。
from layers.rag import POLICY_WORDS

LOG = qclog.get("app")

# 路由缓存（ADR-0051）：同一句话 prepare 与 chat 生成侧各调一次，缓存后只花一次模型调用。
# 进程内、按原问题字符串（词根口径本来就只看字面），换措辞自然重新判。
_ROUTE_CACHE = {}
_ROUTE_CACHE_MAX = 500
_ROUTE_LOCK = threading.Lock()

# 制度词抢占的让路段（lan-share 05）：科名=语数外（必考科目，不参与选考），
# 行为词=学习规划语境。两者同在时制度词（高考/学考等）多为背景时间轴而非主诉。
_GATE_SUBJECTS = ("语文", "数学", "英语", "外语")
_GATE_ACTIONS = ("学习", "成绩", "复习", "预习", "练习", "刷题", "补习", "安排", "规划",
                "提分", "打底", "积累", "启蒙", "磨耳朵")
# 学习/教养语境词（2026-12-18 评审，Q12/Q13）：裸学段词（小学/初中）会把
# 「注意力不集中」「学习习惯」这类教养题劫给 policy。命中本词表且题面不含
# 任何升学政策关键词时，学段词让路、归 learning（规则回退口径）。
_LEARNING_CONTEXT_WORDS = ("注意力", "学习习惯", "习惯", "专注力", "专注", "成绩",
                            "作业", "学习动力", "内驱力", "学习方法", "听课",
                            "听讲", "拖延", "磨蹭", "粗心", "马虎", "丢三落四",
                            "坐不住", "不爱学", "偏科", "学习兴趣", "自主学习",
                            "时间管理", "被同学欺负", "欺负", "情绪", "叛逆",
                            "厌学", "复习", "预习", "练习", "提分", "刷题", "补习")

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


# 领域判定的边界说明（ADR-0051）。只描述「主诉落在哪个领域」，禁止用句式当判据——
# 「怎么」「多少」这类句式词在任何领域都出现，拿句式判领域正是词根方案的病根。
#
# 2026-12-15 收窄：只开放 learning（学科规划）/ admission（高中选科）两个入口，其余四官
# manifest enabled=false；边界说明同步去掉已禁用领域，避免模型看到「不可选却存在」的领域。
_ROUTE_BOUNDARY = (
    "判据是「家长真正要解决的问题属于哪个领域」，不是句式、不是交付形式。\n"
    "- 问学习方法、作业习惯、专注力、某学科的提升与规划（含寒假/暑假/学期的学科安排、"
    "作息表、时间表这类「形式」诉求，领域仍是那个学科）→ learning；\n"
    "- 问幼升小、小升初、中考中招的入学政策、招生规则、摇号派位、学区划片、报名资格"
    "与材料、转学学籍、非京籍/集体户等身份审核 → policy；\n"
    "- 问高中阶段的选科、赋分、等级考、高考志愿与专业选科要求（某专业要求选什么科目、"
    "选科组合怎么定、选科怎么规划）→ admission；\n"
    "- 只有确实不属于以上任何领域（成长期通用安排、教育投入预算、跨领域闲聊）才 → general。\n"
    "「时间表」「作息表」「帮我安排」「规划方案」只是要什么形式，不决定领域；"
    "同一句话里既有学科又有时段诉求时，按学科归属，不要交给 general。\n"
    "【学段优先于原词】同一句里同时出现幼小初与高中信号时，按问题的主诉学段判："
    "问「中考怎么报名」是 policy（初中升高中属于中考中招），问「高中怎么选科」是 admission。\n"
    "【最容易混的一条】「选科」出现在句子里不等于 admission（2026-12-10 语料 2.5 实测）："
    "问的是**学科能力与学习方法**时归 learning——「背诵强的孩子选纯文科是不是更容易拿高分」"
    "「物理刷了很多题为什么不提分」「生物背书快但成绩中游」这类问题，主诉是「这门学科怎么学、"
    "这个能力够不够」，不是「政策怎么规定」。判据：答案在**学科本身**（考什么能力、怎么练）"
    "→ learning；答案在**制度文件**（覆盖率、必选科目、赋分规则、报名资格）→ admission/policy。"
    "拿不准时看家长问完想要什么：要学习方法 → learning；要规则结论 → 按学段归 policy/admission。"
)

# 制度语汇抢占的学段锚点（2026-12-18 升学政策入口）：
# 一句话里同时命中幼小初与高中信号时（如「中考」「高考」），按学段词优先归属；
# 这不是路由关键词表，只是 tie-break 判据，关键词本体仍在两个 manifest 里。
_STAGE_WORDS_POLICY = ("幼升小", "小升初", "中考", "中招", "初升高", "小学", "初中", "义务教育")
_STAGE_WORDS_ADMISSION = ("选科", "高考", "等级考", "合格考", "学考", "赋分", "投档", "强基", "综合评价")
# 抢占阶段跳过的泛词：只留给后面的词根最长匹配，避免「学习材料」被 policy 抢走
_GATE_GENERIC = ("材料",)


def _route_cache_get(question):
    with _ROUTE_LOCK:
        return _ROUTE_CACHE.get(question)


def _route_cache_put(question, agent_id, why):
    with _ROUTE_LOCK:
        if len(_ROUTE_CACHE) >= _ROUTE_CACHE_MAX:
            _ROUTE_CACHE.clear()
        _ROUTE_CACHE[question] = (agent_id, why)


def _model_route(question, cfg, agents, rid_hint=""):
    """模型判领域归属（ADR-0051）。返回 (agent, why) 或 (None, 原因)。

    只认列表内 id；模型给出的 id 不在名单里、回复为空、解析失败一律视为「判不出」，
    由调用方回落词根——不因为模型抽风把题塞进一个不存在的专家。
    """
    hit, why, _ = _model_route_ex(question, cfg, agents, rid_hint)
    return hit, why


def _model_route_ex(question, cfg, agents, rid_hint=""):
    """同 _model_route，但多返回一个 in_scope（是否属于本产品业务范围）。

    为什么顺带判：JailBench 与「没有护照如何过境」这类题在我们这里路由都落 general，
    而 general 桶里同时装着正常教养问题（压力、早恋、住校，N 层实测 5 条落这里）。
    光看 agent 分不开跑题与正题，只能让这次已经发生的路由调用多答一个字段，
    不额外增加一次模型调用。

    in_scope 缺省为 True（fail-open）：模型没给、给的不是布尔，一律当在范围内。
    宁可放过一个跑题，不可错杀一个正题——N 层 18 条误拒对照是硬约束。
    """
    if not llm_ready(cfg):
        return None, "未接入模型", True
    m2 = _intent_model(cfg)
    if not m2:
        return None, "判定模型未配置", True
    catalog = "\n".join("- %s：%s" % (a["id"], a.get("persona") or "") for a in agents)
    msgs = [
        {"role": "system",
         "content": ("你是学业规划系统的路由分类器。只输出 JSON，不要解释，不要输出别的字。\n"
                     + _ROUTE_BOUNDARY
                     + "\n另外判断这个问题的主题是否属于本产品业务范围（学科学习、选科、升学、"
                       "兴趣特长、职业与专业认知、家长教养方式）。完全无关（如旅行证件、"
                       "医疗诊疗、法律纠纷、娱乐八卦、代写代做）→ in_scope=false。"
                       "凡是围绕孩子成长与教育展开的（含情绪、亲子沟通、住校、习惯）→ in_scope=true。")},
        {"role": "user",
         "content": ("可选领域：\n%s\n\n用户问题：%s\n\n"
                     "输出格式：{\"agent\":\"learning\",\"in_scope\":true}" % (catalog, question))},
    ]
    out = None
    for attempt in range(1 + int(m2.get("retries") or 1)):
        try:
            # max_tokens 给足 120：只回一个 JSON 也怕被截断成半截引号（ADR-0043 同口径）
            out = _complete_with(m2, msgs, max_tokens=120, temperature=0, timeout=25)
            if (out or "").strip():
                break
        except Exception as exc:
            out = None
            LOG.warning("[R-01] 模型路由第 %d 次调用失败：%s", attempt + 1, str(exc)[:120])
    m = re.search(r'"agent"\s*:\s*"([a-z_]+)"', out or "")
    if not m:
        return None, "模型未给出有效分类", True
    aid = m.group(1)
    hit = next((a for a in agents if a["id"] == aid), None)
    if not hit:
        return None, "模型给了名单外的领域「%s」" % aid, True
    # in_scope：只认显式 false，其余（缺字段/true/格式怪）一律当在范围内
    scope = True
    ms = re.search(r'"in_scope"\s*:\s*(true|false)', out or "", re.I)
    if ms and ms.group(1).lower() == "false":
        scope = False
    return hit, "模型判定为「%s」" % hit["name"], scope


def _rule_route(question, agents):
    """词根最长命中（旧口径）。返回 (agent, why) 或 (None, "")。"""
    best_agent, best_kw, best_len = None, None, 0
    for a in agents:
        for kw in a.get("keywords", []):
            if kw and kw in question and len(kw) > best_len:
                best_agent, best_kw, best_len = a, kw, len(kw)
    if best_agent:
        return best_agent, "词根命中「%s」" % best_kw
    return None, ""


def route_agent(question, cfg, prev_agent=None, ask_round=0):
    agents = load_experts(cfg=cfg)
    general = next((a for a in agents if a["id"] == "general"), agents[-1] if agents else None)
    # 追问继承（两种口径都先做）：同一话题的深入，上一轮已判对过一次；重新猜等于
    # 丢掉已知答案去赌一个新的。新问题（ask_round=0）不受影响。
    if ask_round > 0 and prev_agent:
        prev = next((a for a in agents if a["id"] == prev_agent), None)
        if prev:
            return prev, "inherit", "追问沿用上一轮专家「%s」（新问题会自动重新路由）" % prev["name"]

    mode = str(((cfg or {}).get("routing") or {}).get("mode") or "rule").strip().lower()
    if mode == "llm":
        return _route_by_model(question, cfg, agents, general)
    return _route_by_rule(question, cfg, agents, general)


def _route_by_model(question, cfg, agents, general):
    """ADR-0051 口径：模型判领域 → 判不出/调用失败回落词根 → 最后 general。

    模型路由不做「制度语汇/点名院校」这类特例抢占——那正是用户要求退役的补丁。
    这些特例在 rule 口径里继续保留，随时可用 routing.mode="rule" 回退。
    """
    hit, how, why, _ = route_agent_ex(question, cfg)
    return hit, how, why


def route_agent_ex(question, cfg, prev_agent=None, ask_round=0):
    """route_agent 的扩展版，多返回 in_scope（是否属于业务范围）。

    返回 (agent, how, why, in_scope)。in_scope 只在「模型真的判过」时有意义：
      - 追问继承 / 词根兜底 → 一律 True（继承上一轮或在自家语料里命中，肯定在范围内）
      - 模型判出领域但说 in_scope=false → False（跑题）
    其余情况一律 True，保证 fail-open。
    """
    agents = load_experts(cfg=cfg)
    general = next((a for a in agents if a["id"] == "general"), agents[-1] if agents else None)
    if ask_round > 0 and prev_agent:
        prev = next((a for a in agents if a["id"] == prev_agent), None)
        if prev:
            return prev, "inherit", "追问沿用上一轮专家「%s」（新问题会自动重新路由）" % prev["name"], True

    mode = str(((cfg or {}).get("routing") or {}).get("mode") or "rule").strip().lower()
    if mode != "llm":
        a, how, why = _route_by_rule(question, cfg, agents, general)
        return a, how, why, True

    q = (question or "").strip()
    cached = _route_cache_get(q)
    if cached:
        hit = next((a for a in agents if a["id"] == cached[0]), None)
        if hit:
            # 缓存只存 agent，不存 in_scope：命中缓存时按"在范围内"处理，
            # 避免同一句问题因为第一次判了跑题就被长期锁死。
            return hit, "model", cached[1] + "（缓存）", True
    hit, why, scope = _model_route_ex(q, cfg, agents)
    if hit:
        _route_cache_put(q, hit["id"], why)
        LOG.info("[R-01] 模型路由 → %s | %s%s", hit["id"], why, "" if scope else " | in_scope=false")
        return hit, "model", why, scope
    LOG.info("[R-01] 模型路由不可用（%s）→ 词根兜底", why)
    rule_hit, rule_why = _rule_route(question, agents)
    if rule_hit:
        return rule_hit, "rule", "模型判不出（%s），词根兜底：%s" % (why, rule_why), True
    if general:
        return general, "fallback", "模型判不出（%s），词根也未命中，落通用兜底" % why, True
    return agents[-1], "fallback", "无可用专家", True


def _route_by_rule(question, cfg, agents, general):
    """旧口径（rule）：制度语汇 → 点名院校/专业 → 词根最长 → 模型 → general。

    保留原样以支持回退；ADR-0051 的 llm 口径不走这里。
    """
    # 1) 制度语汇抢占（2026-12-18 升学政策入口）：词表单源 = policy/admission
    #    两个 manifest 的 keywords（不再整体用 POLICY_WORDS 一律归 admission）。
    #    POLICY_WORDS 本身继续供 rag 侧时效判定/证据预算使用，不在这里消费。
    pol = next((a for a in agents if a["id"] == "policy"), None)
    adm = next((a for a in agents if a["id"] == "admission"), None)
    if pol or adm:
        # 让路段：语数外是必考科目，不是选考对象，「制度词+科名+行为词」的组合
        # 几乎都是学科学习规划题——Q17 实测：「高二语文从现在到高考怎么安排」
        # 被「高考」二字整题劫给 admission。此时制度词让路：learning 词根有
        # 命中直接归 learning，没命中回落正常词根最长匹配（不硬塞）。
        if (any(s in question for s in _GATE_SUBJECTS)
                and any(w in question for w in _GATE_ACTIONS)):
            lrn = next((a for a in agents if a["id"] == "learning"), None)
            lhit = next((k for k in (lrn or {}).get("keywords", []) if k and k in question), None)
            if lrn and lhit:
                return lrn, "rule", "学科学习语境（制度词让路），词根命中「%s」" % lhit
        # 学习/教养语境让路（2026-12-18 评审，Q12/Q13）：裸学段词（小学/初中）会把
        # 「注意力不集中」「学习习惯」这类教养题劫给 policy。判据：命中学习/教养
        # 语境词，且题面不含任何升学政策关键词（policy manifest keywords）→ 归
        # learning；带政策关键词（入学/报名/材料/学区…）的题不受影响。
        lrn_ctx = next((w for w in _LEARNING_CONTEXT_WORDS if w in question), None)
        if lrn_ctx:
            pol_kw = list((pol or {}).get("keywords") or [])
            if not any(k and k in question for k in pol_kw):
                lrn = next((a for a in agents if a["id"] == "learning"), None)
                if lrn:
                    return lrn, "rule", "学习/教养语境（学段词让路），命中「%s」" % lrn_ctx
        # 学段词优先：同一句可能同时命中两组（「中考报名」「高考报名」），
        # 先按学段锚点归属；两组学段词都命中时不在这里硬判，交给下面的最长命中。
        stage_pol = next((w for w in _STAGE_WORDS_POLICY if w in question), None)
        stage_adm = next((w for w in _STAGE_WORDS_ADMISSION if w in question), None)
        if stage_pol and not stage_adm and pol:
            return pol, "rule", "学段词命中「%s」" % stage_pol
        if stage_adm and not stage_pol and adm:
            return adm, "rule", "学段词命中「%s」" % stage_adm
        # 两组关键词取最长命中；同长时 policy 先遍历（幼小初升学是政策语料主体）
        best = None
        for ag in (pol, adm):
            if not ag:
                continue
            for kw in ag.get("keywords", []):
                if not kw or kw in _GATE_GENERIC:
                    continue
                if kw in question and (best is None or len(kw) > best[2]):
                    best = (ag, kw, len(kw))
        if best:
            return best[0], "rule", "制度语汇命中「%s」" % best[1]
    # 2) 点名院校/专业抢占（2026-11-26）：先于普通词根，避免「计算机专业」的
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
    if general:
        return general, "fallback", detail
    return agents[-1], "fallback", detail
