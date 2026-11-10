# -*- coding: utf-8 -*-
"""问诊 · 意图判定与回答骨架。

四层判定：切分 → 模型 → 词根 → 默认。模型判定与检索并行发出，
词根只在模型不可用时兜底，并作为对照写日志。
回答骨架（sections / rules / 字数配额）也在这里拼成提示词片段。
"""
import json
import re
import threading

import qclog
from core.child import detect_updates, expert_line, profile_line
from core.llm import _complete_with, _intent_model
from core.util import _echo_question, _similar_label

LOG = qclog.get("app")

CN_NUM = ["一", "二", "三", "四", "五", "六"]


def pick_variant(t, cue):
    """命中词落在 rec_cues 里就换变体骨架（如 L4 的资源推荐型），否则用主骨架。"""
    v = (t.get("variants") or {}).get("rec")
    if v and cue in (t.get("rec_cues") or []):
        merged = dict(t)
        for k in ("name", "lead", "sections", "rules", "min_chars", "max_chars", "action"):
            if k in v:
                merged[k] = v[k]
        merged["_variant"] = "rec"
        return merged
    return t


INTENT_CACHE = {}


INTENT_CACHE_MAX = 500


INTENT_LOCK = threading.Lock()


WH_WORDS = ("什么", "啥", "哪", "怎么", "如何", "多少", "几", "谁", "为什么", "为啥", "多久")


INTENT_SYS = (
    "你是家长提问分类器。判断家长这句话要什么，只输出 JSON，不要解释。\n"
    "\n"
    "五类：\n"
    "L1 检核/求证：家长先摆出一个说法或判断，再问它对不对、靠不靠谱、来不来得及。\n"
    "L2 决策/对比：在两个以上选项里要拍板。\n"
    "L3 原因/依据：问为什么、凭什么、原理是什么。\n"
    "L4 概念/信息：问定义、参数、价格、年龄门槛、政策原文内容。\n"
    "L5 方案/行动：问路径、办法、怎么走、下一步做什么、有没有好的做法。\n"
    "\n"
    "判定要点：\n"
    "1. 句中出现「A 还是 B」「X 和 Y 怎么选」「选哪个」「哪个好」这类二选一，primary 一律 L2，"
    "句尾带「呢」「吗」也不改判，句中出现「报名线上还是线下」同样归 L2。\n"
    "2. 句尾的「吗」不构成求证。「有好的建议吗」「有什么途径吗」「学费贵吗」是在要方案或信息，不是 L1。\n"
    "   只有句子里已经含有一个待检验的判断（是不是/该不该/真的/靠谱）才是 L1。\n"
    "3. 一句话含多个诉求时先切分，primary 取家长最想要的那个：带「怎么/如何/建议/规划」的诉求优先。\n"
    "4. 费用、名额、年份、政策条文这类客观查询归 L4；要一条可执行的路线归 L5。\n"
    "5. 拿不准时宁可给 L5 或 L4，不要给 L1。\n"
    "\n"
    "追问完全由你决定。你手里有两样输入：家长原话、【档案摘要】。八条原则，按顺序执行：\n"
    "原则一【一轮问完】要家长拍板的事这一轮全部问完，答完直接出方案，中途不再打断。问得少比问得多好。\n"
    "原则二【冲突最优先】先逐项核对【档案摘要】与家长原话：年级、区县、预算、目标国家。"
    "原话提到的值与档案不一致（含家长用「什么区」「别的学校」这类模糊说法指代另一个值）时，"
    "第一条追问必须是「按哪个算」，选项给「按我刚说的 / 按档案 / 两种都按」，并给该条加 \"conflict\":1。不许静默替家长决定。\n"
    "原则三【只问决策，不问事实】能从档案或公开资料查到的（学费、名额、政策条文、年份、划片范围）一律不问。"
    "追问只问只有家长自己知道的取舍：偏好、预算上限、时间投入、否决条件。\n"
    "原则四【每条必须改变答案】想象两个不同答案会导出两份不同方案，才值得问；答了方案也不变的，删掉。\n"
    "原则五【挂在原话上】每条给 anchor：家长原话里连续出现的 2—8 个字。找不到 anchor 的追问对哪道题都成立，是模板，删掉。\n"
    "原则六【依赖排序】一条追问的选项取决于另一条还没答的问题时（先问方向才有该方向的预算），只保留前一条，后一条等下一轮。\n"
    "原则七【让家长点一下就能过】每条 2—4 个互斥选项，按最可能的情况指定 rec；label 一句问话不超过 30 字；"
    "why 不超过 20 字，说清这条怎么改变答案。\n"
    "原则八【专家视角】参考【专家关注项】，从「这个方案要成立还缺什么」出发想追问，"
    "不是从「表单还空着什么字段」出发。是否值得问你自己判断，不必凑满条数。\n"
    "原则九【不许复述】追问不是把家长的问题换个说法问回去：「线上和线下哪种更适合」"
    "「途径有哪些」「学费是多少」都只是原句换皮或反问事实，一律删掉。"
    "二选一的题，追问要落在两个选项的差别上：问家长最在乎什么、哪个条件一票否决。"
    "追问的选项必须是影响取舍的具体条件（如「<差异维度一>」「<差异维度二>」），"
    "不许把原题的两个选项本身当选项填回去——「线上/线下」就是替家长把题再答一遍。\n"
    "条数上限：primary 是 L1 或 L4 最多 2 条，L2/L3/L5 最多 3 条。纯查定义（「X 是什么意思」）可给空数组。\n"
    "\n"
    "下面示例里的文字只是格式示意，一个字都不许抄进你的输出：\n"
    '{"split":["<诉求一>","<诉求二>"],"primary":"L4","secondary":[],"confidence":0.0,'
    '"ask":[{"key":"<前提名 2-6 字>","anchor":"<家长原话里的片段>",'
    '"label":"<一句问话，30 字内>","why":"<怎么改变答案，20 字内>",'
    '"options":["<选项一>","<选项二>"],"rec":"<最可能的那个选项>","conflict":0}]}'
)


def is_ab_choice(question):
    """「A 还是 B」「X 和 Y 怎么选」这类二选一。

    结构本身就是决策，不需要模型猜。之前没有这条，「四线城市报名围棋是
    线上还是线下」被判成 L5 方案题，于是追问问出「这件事您希望什么时候落地」——
    追问问得离谱，根子是题型先判错了。
    """
    q = question or ""
    if re.search(r"(最好还是|不如还是|建议还是|可能还是)", q):
        return False
    if re.search(r"(还是|抑或)", q):
        return True
    if re.search(r"(选哪个|哪个好|选哪|怎么选|哪个更|该选哪)", q):
        return True
    return False


def split_questions(question):
    """把一句话切成若干诉求。只切"含疑问标记"的分句，避免把状语切成果。"""
    parts = [p.strip() for p in re.split(r"[？?！!；;\n]+", question) if p.strip()]
    out = []
    for p in parts:
        # 逗号只在两侧都像独立诉求时才切（右侧带疑问词）
        segs = re.split(r"[，,]", p)
        buf = ""
        for s in segs:
            s = s.strip()
            if not s:
                continue
            if buf and any(w in s for w in WH_WORDS + ("吗", "么")):
                out.append(buf)
                buf = s
            else:
                buf = (buf + "，" + s) if buf else s
        if buf:
            out.append(buf)
    return out or [question]


def intent_from_model(question, cfg, child=None, agent=None):
    """调模型判定。失败按 retries 重试，仍失败返回 None，由词根兜底，绝不阻塞主流程。

    deepseek 首字 2.5-10s、偶发网络抖动，重试一次基本能盖住；
    网关级故障（连续 503）重试也没用，交给词根兜底。
    """
    m = _intent_model(cfg)
    if not m:
        return None
    parts = split_questions(question)
    hint = ""
    if len(parts) > 1:
        hint = "\n（初步切分，仅供参考：%s）" % " ｜ ".join(
            "%d.%s" % (i + 1, p) for i, p in enumerate(parts))
    pl = profile_line(child)
    # 空档案不拼摘要段：拼了反而让模型把「无档案」当成一个有值的档案去核对。
    user = "家长问题：%s%s" % (question, hint)
    if pl:
        user += "\n档案摘要：%s" % pl
    ex = expert_line(agent)
    if ex:
        user += "\n" + ex
    msgs = [
        {"role": "system", "content": INTENT_SYS},
        {"role": "user", "content": user},
    ]
    out = None
    for attempt in range(1 + m.get("retries", 1)):
        try:
            out = _complete_with(m, msgs, max_tokens=m["max_tokens"], temperature=0,
                                 timeout=m["timeout"])
            if (out or "").strip():
                break
            LOG.warning("[T-01] 分类第 %d 次调用返回空回复（%s）", attempt + 1, m["model"])
        except Exception as exc:
            out = None
            LOG.warning("[T-01] 分类第 %d 次调用失败（%s）：%s", attempt + 1, m["model"],
                        str(exc)[:120])
    # 分类失败必须留痕：静默返回 None 会让词根兜底悄悄接管，
    # 「途径」把港大题判成 L5 这类事故查不到根源就是这么来的。
    if not (out or "").strip():
        LOG.warning("[T-01] 分类重试后仍失败（%s），本次退词根判定", m["model"])
        return None
    # 有的模型（glm 系）喜欢把 JSON 包进 ```json 围栏，先剥掉再解析
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (out or "").strip())
    obj = None
    hit = re.search(r"\{[\s\S]*\}", cleaned)
    if hit:
        try:
            obj = json.loads(hit.group(0))
        except Exception:
            obj = None
    if not isinstance(obj, dict):
        # 预览里带 "conf 就到头，多半是 max_tokens 把 JSON 截断了——
        # 180 这种小配额不够 split+secondary+confidence+ask 一起输出
        LOG.warning("[T-01] 分类模型输出无法解析为 JSON（疑似截断）：%r", (cleaned or "")[:100])
        return None
    primary = str(obj.get("primary") or "").strip().upper()
    if primary not in ("L1", "L2", "L3", "L4", "L5"):
        LOG.warning("[T-01] 分类模型给出的类型无效：%r", primary)
        return None
    sec = [str(x).strip().upper() for x in (obj.get("secondary") or []) if str(x).strip().upper() in
           ("L1", "L2", "L3", "L4", "L5")]
    # 置信度只作参考：小模型经常直接给 0 或 1，给 0 不代表它没把握，
    # 所以 0 一律当作"未给"（None），只有明确落在 (0,0.5) 才算低置信。
    try:
        conf = float(obj.get("confidence"))
    except Exception:
        conf = None
    if conf is not None and (conf <= 0 or conf > 1):
        conf = None
    split = [str(x).strip() for x in (obj.get("split") or []) if str(x).strip()]
    # 冲突豁免需要知道真冲突是什么：代码侧检出后传给机械闸
    conflicts = detect_updates(question, child) if child else []
    asks = _parse_ask(obj, question, conflicts)
    # 原始条数必须留痕：追问 0 条时才分得出「模型没给」还是「被机械闸拦了」
    raw_n = len(obj.get("ask") or [])
    if raw_n != len(asks):
        LOG.info("[T-01] 模型追问原始 %d 条，校验后保留 %d 条", raw_n, len(asks))
    return {"primary": primary, "secondary": _filter_secondary([x for x in sec if x != primary], question),
            "confidence": conf, "split": split, "ask": asks}


ASK_MAX = 3


FACT_WORDS = ("年级", "几年级", "区县", "哪个区", "成绩", "分数", "排名", "学校名",
              # 目标年份永远可由年级推算（timeline_facts），问家长等于没算
              "哪一年", "哪年")


WEAK_ANCHORS = {"孩子", "这个", "那个", "事情", "问题", "情况", "方面", "现在",
                "时候", "一下", "我们", "你们", "请问", "还是", "什么", "怎么"}


ASK_FACT_WORDS = ("是多少", "多少钱", "流程是", "有哪些", "优缺点", "区别", "是什么",
                  "怎么样", "如何办理", "贵不贵", "哪个好", "是怎样的",
                  "是指", "什么意思", "指什么", "含义", "概念是", "定义")


CERTAIN_WORDS = ("真的", "是不是", "对不对", "对吗", "靠谱", "算不算", "值不值",
                 "有必要", "来得及", "行不行", "好不好", "能不能")


ECHO_WORDS = ("您想了解", "您希望了解", "想了解哪", "想知道哪", "需要了解哪", "帮您分析",
              "了解", "哪种", "更适合", "更合适")


PLAN_WORDS = ("升学", "择校", "留学", "国际", "港", "高考", "中考", "转轨",
              "规划", "路线", "途径", "报班", "志愿", "报考", "身份")


PATH_TEMPLATE = ("现在就走", "先做准备", "这条路", "多久内落地", "时间窗口")


def _parse_ask(obj, question, conflicts=()):
    """校验模型给的追问：机械闸门（格式/锚点/去重），宁缺毋滥。

    conflict 标记只在两种条件同时满足时才豁免事实过滤：
    代码确实检出了档案冲突，且这条追问确实对着冲突值问。
    否则降级走普通闸门——实测 glm 会把「档案里已有的区县」也标成
    conflict 来绕过滤（「您所在的城市与区县是？」，档案里明明有），
    无条件豁免等于给无效追问留后门。拦下来的真冲突由
    plan_clarify 的代码兜底补问，红线不丢。
    """
    out = []
    for a in (obj.get("ask") or []):
        if len(out) >= ASK_MAX:
            break
        if not isinstance(a, dict):
            continue
        key = str(a.get("key") or "").strip()
        label = str(a.get("label") or "").strip()
        opts = [str(x).strip() for x in (a.get("options") or []) if str(x).strip()][:4]
        if not key or not label or len(opts) < 2:
            continue
        if len(key) > 12 or len(label) > 60:
            continue
        # 追问必须锚在本题的对象上：anchor 得是家长原话里真实存在的一段。
        # 模型最常犯的错是把示例里的「现在就走还是先做准备」抄过来，
        # 抄来的句子在本题里找不到锚点，在这里一刀切掉。
        # 这一关比关键词匹配可靠：它不判断「这句话像不像追问」，
        # 只判断「这句话是不是冲着本题说的」。
        anchor = str(a.get("anchor") or "").strip()
        if not (2 <= len(anchor) <= 8) or anchor not in question or anchor in WEAK_ANCHORS:
            why_bad = ("不在原句里" if anchor not in question
                       else "太泛" if anchor in WEAK_ANCHORS else "长度不合法")
            LOG.info("[P-06] 丢弃模板追问（锚点%s）| %s | anchor=%r", why_bad, label, anchor)
            continue
        conflict = a.get("conflict") in (1, "1", True, "true")
        if conflict and conflicts:
            # 必须对着冲突值问（原话里的新值出现在追问文本里）
            surface = label + "".join(opts) + anchor
            if not any(u["value"] in surface for u in conflicts):
                conflict = False
        elif conflict:
            conflict = False
        if not conflict:
            # 问事实是无效追问：系统已有档案，或者根本推得出来
            if any(w in key or w in label for w in FACT_WORDS):
                continue
            # 反过来问家长「学费是多少」——这是家长问我们的，不是他该答的前提
            if any(w in label for w in ASK_FACT_WORDS):
                LOG.info("[P-06] 丢弃反问事实的追问 | %s", label)
                continue
        # 复述问题不算追问
        if any(w in label for w in ECHO_WORDS) or _echo_question(label, question):
            continue
        # 把升学路径的前提套到作业拖拉上，是模型抄示例，不是真缺口
        if not any(w in question for w in PLAN_WORDS) and any(w in label for w in PATH_TEMPLATE):
            continue
        # 和已选中的追问重复
        if any(_similar_label(label, x["label"]) for x in out):
            continue
        rec = str(a.get("rec") or "").strip()
        out.append({
            "key": key,
            "label": label,
            "anchor": anchor,
            "why": str(a.get("why") or "").strip()[:60],
            "options": opts,
            "rec": rec if rec in opts else opts[0],
            "conflict": 1 if conflict else 0,
        })
    return out


SEC_CUES = {
    "L1": ("是不是", "对不对", "对吗", "靠谱", "真的", "算不算", "来得及", "有必要"),
    "L2": ("还是", "选哪", "哪个", "对比", "二选一", "要不要"),
    "L3": ("为什么", "为啥", "原因", "原理", "凭什么"),
    "L4": ("多少", "贵", "费用", "学费", "收费", "几岁", "多大", "是什么", "什么意思",
           "什么叫", "区别", "名额", "分数", "条件"),
    "L5": ("怎么", "如何", "建议", "办法", "规划", "步骤", "路径", "途径", "路线"),
}


def _filter_secondary(sec, question):
    """保留在句子里能找到字面依据的次类型，最多 1 个（多诉求极少超过两类）。"""
    out = [x for x in sec if any(c in question for c in SEC_CUES.get(x, ()))]
    return out[:1]


def intent_from_rules(question, cfg):
    """词根兜底。只作模型不可用时的退路，不再单独拍板。

    与旧实现的差别：删掉了「句尾是吗就归 L1」这条确定性错误的保底规则——
    「有什么途径吗」「有好的建议吗」都带"吗"，却完全不是在求证。
    现在只有「句尾是非问 + 全句无特指疑问词」才允许落 L1。
    """
    ic = cfg.get("intent") or {}
    types = {t["id"]: t for t in (ic.get("types") or [])}
    default_id = ic.get("default") or "L5"
    for tid in (ic.get("order") or []):
        if tid == default_id:
            continue
        t = types.get(tid)
        if not t:
            continue
        hit = next((c for c in (t.get("cues") or []) if c in question), None)
        if hit:
            return pick_variant(t, hit), "词根命中「%s」" % hit
    # 方案类词根要先于「句尾吗」规则：「有好的建议吗」含"建议"，不是在求证。
    # 这类词不参与上面的循环（方案类是默认类型），单独查一次。
    d0 = types.get(default_id)
    if d0:
        hit5 = next((c for c in (d0.get("cues") or []) if c in question), None)
        if hit5:
            return pick_variant(d0, hit5), "词根命中「%s」" % hit5
    if re.search(r"[吗么]\s*[？?!！]?\s*$", question) and not any(w in question for w in WH_WORDS):
        l1 = types.get("L1")
        if l1:
            return l1, "句尾是非问且无特指疑问词 → 归入检核/求证"
    return types.get(default_id), "词根未命中 → 归入方案类"


def _remember_intent(key, tid, why, cue, sec, ask=None):
    """家长问题模板化程度高，同题重复问很多，缓存能省掉绝大部分分类调用。"""
    with INTENT_LOCK:
        if len(INTENT_CACHE) >= INTENT_CACHE_MAX:
            INTENT_CACHE.clear()
        INTENT_CACHE[key] = (tid, why, cue, list(sec or []), list(ask or []))


def cached_ask(question):
    """取同一道题上次模型给的追问建议（判定阶段一起算出来的，不额外调用）。"""
    with INTENT_LOCK:
        cached = INTENT_CACHE.get((question or "").strip())
    return list(cached[4]) if cached else []


def detect_intent(question, cfg, child=None, agent=None):
    """返回 (类型配置, 判定说明)。模型优先，词根保底，结果按问题缓存。

    追问建议（ask）随判定一起算、一起缓存。缓存 key 只有问题原文，
    意味着 ask 是按题算的、不区分档案——本系统是单档案本地应用，
    档案基本不变，可以接受；冲突裁决另有代码兜底（plan_clarify），
    用的是实时档案，不吃缓存，所以档案改了也不会问出过期的冲突。
    """
    ic = cfg.get("intent") or {}
    if not ic.get("enabled"):
        return None, "未启用"
    types = {t["id"]: t for t in (ic.get("types") or [])}
    default_id = ic.get("default") or "L5"
    mode = ((ic.get("llm") or {}).get("mode") or "on").lower()

    key = question.strip()
    with INTENT_LOCK:
        cached = INTENT_CACHE.get(key)
    if cached:
        tid, why, cue, sec, _ask = cached
        t = types.get(tid)
        if t and sec:
            t = dict(t)
            t["_secondary"] = list(sec)
        return (pick_variant(t, cue) if (t and cue) else t), why + "（缓存）"

    # 词根先算一次：既是兜底，也是模型判定的对照
    rule_t, rule_why = intent_from_rules(question, cfg)
    rule_id = rule_t["id"] if rule_t else default_id

    got = None
    try:
        got = intent_from_model(question, cfg, child, agent)
    except Exception as exc:
        LOG.warning("[T-01] 模型判定失败：%s：%s", type(exc).__name__, str(exc)[:120])

    if got:
        tid = got["primary"]
        conf = got["confidence"]
        conf_txt = "置信 %.2f" % conf if conf is not None else "未给置信"
        if mode == "shadow":
            # 影子模式：只记日志，仍按词根结论作答，用于上线前比对
            LOG.info("[T-01] 模型判定 shadow | 模型=%s | 词根=%s | %s | 次类=%s | 切分=%s",
                     tid, rule_id, conf_txt, ",".join(got["secondary"]) or "-",
                     " / ".join(got["split"]) or "-")
            t = types.get(rule_id) or rule_t
            _remember_intent(key, rule_id, rule_why, None, [], got.get("ask"))
            return t, rule_why
        # 二选一结构是确定性的：模型常把它当方案题，
        # 「四线城市报名围棋是线上还是线下」就被判成 L5，
        # 于是追问弹出「什么时候落地」。这里直接改判，不给模型留空间。
        if is_ab_choice(question):
            if tid != "L2":
                LOG.info("[T-01] 二选一结构 → 改判 L2（模型给 %s）", tid)
                tid = "L2"
        elif any(w in question for w in CERTAIN_WORDS) and not any(w in question for w in WH_WORDS):
            # 家长已经摆出一个判断在等确认（「学奥数真的有用吗」），模型容易读成
            # 「问原因」给 L3。判据是求证词，不是「吗」——「有好的建议吗」不受影响。
            if tid != "L1":
                LOG.info("[T-01] 求证词 → 改判 L1（模型给 %s）", tid)
                tid = "L1"
        t = types.get(tid)
        if t:
            if got["secondary"]:
                t = dict(t)
                t["_secondary"] = got["secondary"]
            agree = "一致" if tid == rule_id else "覆盖词根 %s" % rule_id
            why = "模型判定 %s（%s，%s%s）" % (
                tid, conf_txt, agree,
                "；次类 " + ",".join(got["secondary"]) if got["secondary"] else "")
            if conf is not None and conf < 0.5:
                why += "；置信偏低，已并入词根结论"
                t = types.get(rule_id) or t
                tid = rule_id
            cue = next((c for c in (t.get("cues") or []) if c in question), None)
            _remember_intent(key, tid, why, cue, got["secondary"] if tid == got["primary"] else [],
                             got["ask"])
            LOG.info("[T-01] 模型判定 | %s | %s | 词根=%s | 次类=%s | 切分=%s",
                     tid, conf_txt, rule_id,
                     ",".join(got["secondary"]) or "-", " / ".join(got["split"]) or "-")
            return pick_variant(t, cue) if cue else t, why

    # 失败不写缓存：缓存只放模型真实判定的结果。否则一次网络抖动会把
    # 词根结论固化成 500 条缓存——「途径」判 L5 就是这么烙进去的，
    # 重启服务都洗不掉。宁可下次同题多花一次分类调用，也不固化错误。
    return rule_t, ("模型不可用，" if not got else "模型结论无效，") + rule_why


def intent_block(intent):
    """把类型骨架拼成提示词片段：简单版规则 + 特别规范 + 详细版章节（末尾固定两章）。

    字数配额直接标在每节标题后面，而不是只在末尾写一句总要求：
    总要求小模型经常当没看见，标在它正要写的那一行上才管用。
    """
    if not intent:
        return ""
    secs = intent.get("sections") or []
    lo_all, hi_all = intent.get("min_chars", 300), intent.get("max_chars", 520)
    # 首段 60 + 固定两章 70 + 标题与换行约 20，剩下的才是正文
    per = max(60, (hi_all - 150) // max(1, len(secs)))
    if intent.get("action"):
        per = max(50, (hi_all - 180) // max(1, len(secs)))
    per = min(per, 90)
    lines = ["## %s、%s" % (CN_NUM[i] if i < len(CN_NUM) else str(i + 1), nm)
             for i, nm in enumerate(secs)]
    if intent.get("action"):
        lines.append("## 先做一件事")
    lines.append("## 给您的提醒")
    lines.append("## 下一步可以问")
    # 配额单独成段、按节编号，绝不能写进标题行：写进去模型会把括号原样抄成标题
    quota_lines = "；".join("%s 不少于 50 字、不超过 %d 字" % ((CN_NUM[i] if i < len(CN_NUM) else str(i + 1)), per)
                            for i in range(len(secs)))
    if intent.get("action"):
        quota_lines += "；先做一件事 ≤25 字"
    quota_lines += "；给您的提醒、下一步可以问各 ≤35 字"
    # 模型爱在结尾补一段「（注：参考[1]显示……）」，把 35 字的反问章写成 120 字。
    # 只靠配额压不住，必须明确「到这就结束」。
    quota_lines += ("。全文写到「下一步可以问」就结束，后面不许再有任何括注、注释、"
                    "参考文献汇总、总结语或补充说明；该章最多 2 个问句，每个问句不超过 20 字")
    rule_txt = ""
    rules = intent.get("rules") or []
    if rules:
        rule_txt = "本题类型特别规范（与统一要求同等效力）：\n" + "".join("- %s\n" % r for r in rules)
    # 角色与表达来自竞品提示词：规则只能约束「不许写什么」，
    # 定不了「以什么身份、什么口气写」。这一段负责定调，改成规则会失效。
    role_txt = ""
    if intent.get("role"):
        role_txt = "【本题角色】%s\n" % intent["role"]
    if intent.get("voice"):
        role_txt += "【本题表达】比统一要求的措辞规范更具体，冲突时以本节为准：\n" \
                    + "".join("- %s\n" % v for v in intent["voice"])
    sec_rule = ""
    sec = intent.get("_secondary") or []
    if sec:
        # 一句话叠了两类诉求时，主骨架照旧，次诉求补一小节：
        # 主类型是方案，不等于可以不回答同一句里问的价格。
        sec_rule = ("本问题另含 %s 类诉求：骨架不变，在正文对应章节内补一小节正面回答它，"
                    "不要另起一级标题，也不要只答主诉求。\n" % "、".join(sec))
    return (
        "\n【本题类型】%s（%s）\n"
        "%s"
        "%s（首段不超过 60 字，一句话说完，不讲背景）\n"
        "%s\n"
        "%s"
        "骨架固定：按下面顺序写，标题文字可按内容微调，但不得增删章节、不得改顺序。\n"
        "%s\n"
        "字数配额（硬要求）：%s。每节最多 3 条要点、每条不超过 25 字；"
        "标题行必须是纯文字，不得出现任何字数说明、表情符号或括号注解；写完一节先数字数，超了就删解释句，只留结论和动作。\n"
        "「下一步可以问」只写 1—2 个有判断价值的反问，禁止写「还有什么想问的吗」，"
        "也不许重复【本次已知信息】里家长已经确认过的内容。\n"
        "全文硬上限 %d 字，目标 %d—%d 字。宁可少讲一个细节，也不许超。\n"
        % (intent.get("name"), intent.get("id"), role_txt,
           intent.get("lead", ""),
           rule_txt, sec_rule, "\n".join(lines), quota_lines,
           hi_all, lo_all, hi_all)
    )


def intent_postcheck(rid, intent, text):
    """G-12 后验：章节完整性 + 字数达标。纯日志记录，不阻断流式、不提示用户。

    同时报出最长的一节：超字数往往是某一节写成了小作文，
    只看总数看不出该削哪一章。
    """
    if not intent:
        return
    secs = intent.get("sections") or []
    # 期望章节 = 正文章节 +（先做一件事）+ 给您的提醒 + 下一步可以问
    expect = len(secs) + (1 if intent.get("action") else 0) + 2
    heads = len(re.findall(r"(?m)^## ", text))
    n = len(text.strip())
    lo, hi = intent.get("min_chars", 300), intent.get("max_chars", 520)
    # 每节字数：按二级标题切段，取最长的一节
    longest, best = "-", -1
    for p in re.split(r"(?m)^## ", text)[1:]:
        title, _, body = p.partition("\n")
        if len(body) > best:
            best = len(body)
            longest = "[%s]%d字" % (title.strip()[:8], len(body))
    if heads != expect:
        verdict = "章节不符"
    elif n > hi:
        verdict = "超 %d 字" % (n - hi)
    elif n < lo:
        verdict = "少 %d 字" % (lo - n)
    else:
        verdict = "达标"
    msg = ("[%s] G-12 后验 | 章节 %d/%d | 字数 %d（要求 %d—%d）| 最长节 %s | %s"
           % (rid, heads, expect, n, lo, hi, longest, verdict))
    # 不达标进 WARNING：字数失控和模型漏章节是两类不同的问题，翻 info 日志看不出来
    (LOG.info if verdict == "达标" else LOG.warning)(msg)
