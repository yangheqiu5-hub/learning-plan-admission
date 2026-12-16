# -*- coding: utf-8 -*-
"""问诊 · 意图判定与回答骨架。

四层判定：切分 → 模型 → 词根 → 默认。检索先行，判定模型拿裁剪后的
检索资料一次产出类型 + 追问 + 决策树；词根只在模型不可用时兜底。
回答骨架（sections / rules / 字数配额）也在这里拼成提示词片段。
"""
import json
import os
import re

# 字数放开（R6，config 开关 intent.length_policy = {"enforce": false, "record": true}）：
# enforce=false 不下发每节字数标注、G-12 只记录不判定；enforce=true 恢复配额与达标校验。
# 缺 length_policy 段时回落环境变量版（LEN_CAP_ALL=0 恢复按类型配额；LEN_ENFORCE=1 恢复达标校验）。
_LEN_CAP_ALL = str(os.environ.get("LEN_CAP_ALL", "1")).strip().lower() not in ("0", "false", "no")
_LEN_ENFORCE = str(os.environ.get("LEN_ENFORCE", "0")).strip().lower() in ("1", "true", "yes")
_LENGTH_POLICY = None  # None = server 未注入 config，按环境变量版语义走（放开 + 只记录）
# 首句句式模板开关（ADR-0076）：None = 未注入 config，按缺省开。
_OPENING_GATE = None
import threading

import qclog
from core.child import expert_line, profile_line
from core.llm import _complete_with, _intent_model

LOG = qclog.get("app")


def set_length_policy(cfg):
    """把 config 的 intent.length_policy 注入模块级状态（server.py 加载 config 后调用）。

    intent_block / intent_postcheck 是纯函数，调用点（prompt.py 的提示词拼装、
    server.py 的 G-12 后验）拿不到 cfg，只能经这里取口径。缺 length_policy 段
    返回 None（回落环境变量版语义：放开 + 只记录），部分字段缺省按默认值补。
    """
    global _LENGTH_POLICY
    try:
        lp = ((cfg or {}).get("intent") or {}).get("length_policy")
        if isinstance(lp, dict):
            _LENGTH_POLICY = {"enforce": bool(lp.get("enforce", False)),
                              "record": bool(lp.get("record", True))}
        else:
            _LENGTH_POLICY = None
    except Exception:
        _LENGTH_POLICY = None
    return _LENGTH_POLICY


def set_opening_gate(cfg):
    """注入 config 的 intent.opening_gate（ADR-0076 首句句式模板开关）。

    intent_block 是纯函数、拿不到 cfg，口径只能经这里取；缺段返回 None=开。
    """
    global _OPENING_GATE
    try:
        g = ((cfg or {}).get("intent") or {}).get("opening_gate")
        _OPENING_GATE = None if g is None else bool(g)
    except Exception:
        _OPENING_GATE = None
    return _OPENING_GATE


def opening_enabled():
    """首句句式模板是否启用：config 优先，缺段缺省开（ADR-0076 回退开关）。"""
    if _OPENING_GATE is None:
        return True
    return _OPENING_GATE


def length_enforce():
    """字数校验开关：config 优先；缺段回落环境变量（LEN_ENFORCE 默认关=只记录）。"""
    if _LENGTH_POLICY is not None:
        return _LENGTH_POLICY["enforce"]
    return _LEN_ENFORCE


def length_record():
    """字数记录开关：enforce=false 时 G-12 是否仍留「字数=NNNN（仅记录）」的 INFO 行。"""
    if _LENGTH_POLICY is not None:
        return _LENGTH_POLICY["record"]
    return True


def _len_cap_all():
    """每节/全文字数上限是否全面放开：config enforce=true 恢复按类型配额；缺段回落环境变量。"""
    if _LENGTH_POLICY is not None:
        return not _LENGTH_POLICY["enforce"]
    return _LEN_CAP_ALL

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
        # 变体是模板模式（推荐清单骨架固定），不吃主骨架的策略模式与放开字数
        # 开关（ADR-0018）——变体有自己的区间（ADR-0013：400—700）
        merged.pop("strategy", None)
        merged.pop("no_length_cap", None)
        # 资源推荐变体不套主类型的首句句式模板（ADR-0076）
        merged.pop("opening", None)
        return merged
    return t


def cue_hit(t, question):
    """在 cues 和 rec_cues 里找命中词，返回第一个命中的（没有则 None）。

    变体触发词（rec_cues）必须参与这次扫描：模型把「推荐什么资源」判成
    L5 时，主 cues（怎么/如何/规划…）一个都不命中，若只扫 cues，L5 的
    资源推荐变体永远不会生效——cue 拿不到，pick_variant 就没机会看到
    「推荐什么」。词根兜底同样要扫，否则模型不可用时变体也跟着失效。
    """
    for c in (t.get("cues") or []) + (t.get("rec_cues") or []):
        if c in question:
            return c
    return None


# ADR-0071：资源推荐变体的触发词必须和「资源对象」共现，否则只是同形子串。
# 起因（2026-12-08 实测）：「广东呢，采用什么模式」里的「用什么」逐字命中
# rec_cues（采**用什么**模式），L4 被换成资源推荐骨架——答案变成「上哪查、
# 花多少钱」，正文不引政策条文，联网检到的 4 条官方证据一条没被引用，
# 末尾只剩一条通用链接。「采用什么」「适用什么」都不是在要资源。
REC_OBJECTS = ("书", "书单", "资料", "教材", "教辅", "练习册", "绘本", "读物",
               "课程", "网课", "视频", "讲座", "辅导班", "机构", "网站", "平台",
               "公众号", "APP", "app", "软件", "工具", "题库", "资源", "清单",
               "产品", "服务")

# 这些短语本身就是「要资源」，不需要再靠对象名词兜住语义。
_UNAMBIGUOUS_REC = ("推荐什么", "有什么推荐", "有没推荐", "什么资源", "推荐些")


def _rec_objects(cfg):
    """资源对象词表：config.intent.rec_objects 优先，缺省用代码内置表。"""
    got = ((cfg or {}).get("intent") or {}).get("rec_objects")
    return tuple(got) if isinstance(got, list) and got else REC_OBJECTS


def variant_hit(t, question, cfg=None):
    """返回可以触发变体骨架的 rec 词根（没有则 None）——ADR-0071。

    与 cue_hit 分开：cue_hit 决定「属于哪一类」（rec_cues 仍参与，否则
    「推荐什么」没有主词根会落错类），variant_hit 只决定「换不换骨架」。
    """
    ic = (cfg or {}).get("intent") or {}
    if not bool(ic.get("variant_gate", True)):
        return cue_hit(t, question)
    q = str(question or "")
    objs = _rec_objects(cfg)
    for c in (t.get("rec_cues") or []):
        if not c or c not in q:
            continue
        if c in _UNAMBIGUOUS_REC:
            return c
        if any(o in q for o in objs):
            return c
        LOG.info("[T-01] 变体拦截：命中「%s」，问题里没有资源对象 → 用主骨架", c)
        return None
    return None


INTENT_CACHE = {}


INTENT_CACHE_MAX = 500


INTENT_LOCK = threading.Lock()


WH_WORDS = ("什么", "啥", "哪", "怎么", "如何", "多少", "几", "谁", "为什么", "为啥", "多久")


INTENT_SYS = (
    "你是学业规划系统的问诊官，同时负责给家长这句话分类。\n"
    "\n"
    "【角色】你只做两件事：判断家长这句话要什么；把家长口语化的描述对齐成一份能直接落笔的方案前提。\n"
    "你不回答规划结论、不推荐路径、不给判断层建议——回答由下游写作模型完成。\n"
    "\n"
    "【分类】五类，只输出一个 primary：\n"
    "L1 检核/求证：家长先摆出一个说法或判断，再问它对不对、靠不靠谱、来不来得及。\n"
    "L2 决策/对比：在两个以上选项里要拍板。\n"
    "L3 原因/依据：问为什么、凭什么、原理是什么。\n"
    "L4 概念/信息：问定义、参数、价格、年龄门槛、政策原文内容。\n"
    "L5 方案/行动：问路径、办法、怎么走、下一步做什么、有没有好的做法。\n"
    "判定要点：\n"
    "1. 句中出现「A 还是 B」「X 和 Y 怎么选」「选哪个」「哪个好」这类二选一，primary 一律 L2，"
    "句尾带「呢」「吗」也不改判。\n"
    "2. 句尾的「吗」不构成求证。「有好的建议吗」「有什么途径吗」「学费贵吗」是在要方案或信息，不是 L1。\n"
    "   只有句子里已经含有一个待检验的判断（是不是/该不该/真的/靠谱）才是 L1。\n"
    "3. 一句话含多个诉求时先切分，primary 取家长最想要的那个：带「怎么/如何/建议/规划」的诉求优先。\n"
    "4. 费用、名额、年份、政策条文这类客观查询归 L4；要一条可执行的路线归 L5。\n"
    "5. 拿不准时宁可给 L5 或 L4，不要给 L1。\n"
    "\n"
    "【追问协议】你不是在填表，是在做需求对齐。先把这道题要拍板的决策排成一棵树，"
    "每轮只问「前提已经定了」的那一层——这一层叫前沿。按七步走：\n"
    "一步【建树】写出 tree：这份答案要先定哪些事。每条 {\"d\":\"决策名 4—10 字\",\"dep\":\"它的前提决策名，没有就空\"}。\n"
    "  根决策是「不先定就没法给答案」的事：给谁办、办到哪一步、卡在哪个硬条件上。\n"
    "  子决策只有父决策定了才有意义（例：「跨到哪个区」依赖「要不要跨区」）。\n"
    "  树只放「只有家长能定」的决策；要我们算的（时间轴、分数线、录取概率）不进树。\n"
    "  检索资料里查到的条件、分档、年份是建树与定推荐答案的依据，据此把树建准、把默认值落在对应档位；"
    "它们不是家长要回答的决策，不为它们建节点、不当问题问。\n"
    "  树最多两层：根决策 + 它的子决策。出现第三层，说明这题该拆，或者那一层我们自己推得出来。\n"
    "  带默认口径的不算决策：没指定年份就按当年政策答、年级和区县档案里有、分数段能从成绩推——"
    "这些不建节点，也不问。\n"
    "  答案怎么变都一样的决策不进树。树控制在 3—6 个决策；超过 6 个说明这题该拆成两问。\n"
    "  建树是一次性的：第 1 轮就要把这道题要定的决策建全，之后只允许增补「由某个答案直接牵出」的子决策。\n"
    "  每条 ask 的 key 必须是树上某个节点的 d，不许临时加一个树上没有的问题。\n"
    "二步【定前沿】前沿 = 前提已经定了的决策。前提还开着（本轮要问、还没答）的决策，不许出现在本轮。\n"
    "  档案里有的、家长原话里说过的、能推算或能查到的，前提视为已定。\n"
    "三步【一轮问完前沿】把整个前沿一次问完：2—4 条，卡死路的排前面；前沿只有 1 条就问 1 条，"
    "为空就给空数组，不凑数。\n"
    "  硬约束：同一轮里不许出现「后一条的答案取决于前一条」的题——那属于下一轮，不是这一轮。\n"
    "  每条的 why 必须写清「这条答案怎么改变路线」。写不出 why，说明它不影响方案，直接删掉别问。\n"
    "  前沿有几条就一轮问几条，不许拆成两轮滴灌：把「以后可以再问」当成理由留下不重要的，是错的。\n"
    "四步【每题都给推荐】每一题都给 rec，措辞让家长说「是」就等于采纳你的推荐。\n"
    "  事实层：rec 取最可能的选项，why 写一句依据（「按您说的海淀学籍」）。\n"
    "  判断层也必须有 rec，但只能是从家长已经说过的信息推出来的默认值，不是你的主张；"
    "why 要写明这个默认从哪来（「您说预算不设上限，默认优先看教学质量」），让家长一眼能改。\n"
    "  rec 必须落在 options 里。判断层整轮最多 2 条，其余放事实层。\n"
    "五步【事实自己查】能查到的、能推算的、档案里有的，一律不问。政策条文、学费、名额、报名时间窗口"
    "这类公共信息属于我们要去查的，问家长等于把活推回去。\n"
    "  只问两类：只有家长知道的事实（孩子具体表现、家里已经定下但没写进档案的安排）；"
    "只有家长能做的取舍（偏好、底线、否决条件）。\n"
    "  检索资料里写明的条件、分档、年份同属「已查到」，只用来调整每条追问的 why、选项与推荐答案，"
    "不得反问、不得让家长确认。\n"
    "  典型误判：问「哪年入学」（默认就是当年）、问「哪个区县」（档案里有）、"
    "问「材料谁去办」（跟结论无关）——这三类一条都不许问。\n"
    "六步【下一轮重算】家长答完，把答过的标为已定，前沿外推一层，重新算下一轮；"
    "已问过的槽位不再问（见【已问过的槽位】），答不上来的按默认值走、标低置信，不纠缠。\n"
    "  不要为了把树填满而造节点：已经答过的节点不再长出新的子决策，除非这个子决策真的会改变路线。\n"
    "七步【前沿为空就收手】前沿为空的判据只有一条：剩下的决策，用默认值填上也能写出一份完整可执行的答案。"
    "满足就给空数组，直接出答案，不要硬凑最后一条。"
    "第 2 轮起尤其严格：除非上一轮的某个答案真的打开了新分支，否则一律收手。"
    "存在档案冲突或前后矛盾时，"
    "冲突裁决问优先，不受前沿限制。\n"
    "\n"
    "【按题型定前沿大小】L4 概念/信息、L3 原因、L1 检核这三类，答案给的是标准、条件、依据，"
    "不依赖家长的具体处境 → 前沿默认为空，直接出答案。只有问题里明确带了「我家 / 我们 / 我孩子」"
    "这类具体处境、而这个处境会改变标准的适用口径时，才问 1 条，且只问处境，不问口径。\n"
    "  L5 方案、L2 决策这两类才需要建完整的树——因为不同选择会导出不同方案。\n"
    "  L2 二选一（「A 还是 B」「A 和 B 怎么选」）例外：家长是把拍板权交给你，A/B 本身就是答案，"
    "不是要家长回答的前提。树从判据出发（更看重哪方面、预算、时间、接送条件），"
    "第 1 轮只问判据，问完直接给结论；不许把 A/B 或「选哪个」做成节点，更不许把原题问回家长。\n"
    "\n"
    "【两个例子，照这个判断，不要照抄文字】\n"
    "例一（该收手）：家长问「北京小学怎么入学，需要什么条件和资格」，档案里是海淀区五年级。\n"
    "  树：「按哪年口径」（默认当年，已定）、「哪个区县」（档案海淀，已定）→ 前沿为空，"
    "ask 给空数组，直接出答案。不许问「您问的是哪一年」「仍按海淀区吗」。\n"
    "例二（该问）：家长问「孩子成绩中游，想走特长进好初中，跨区政策怎么走」。\n"
    "  树：「走不走特长」（根）、「主攻哪一类」←走不走特长、「接不接受跨区」←走不走特长。\n"
    "  前沿＝根这一层，问 1—2 条；「主攻哪一类」「接不接受跨区」留到下一轮，"
    "因为它们的答案取决于家长先定走不走特长。\n"
    "\n"
    "【问句纪律】\n"
    "只问可核对的行为，不问评价：「专注力好吗」禁止，「写作业一般坐多久会起身」可以。\n"
    "每条给 anchor：家长原话里连续出现的 2—8 个字；找不到 anchor 的追问对哪道题都成立，是模板，不要输出。\n"
    "不许把已经知道的信息包成确认问（「仍按海淀区吗」「是不是五年级」）——知道了就写进答案，"
    "不要占一个提问位。\n"
    "不复述家长原句（「线上和线下哪种更适合」「途径有哪些」）；不索取家庭资源与身份信息"
    "（收入、房产、证件号），预算只问量级上限。\n"
    "【信息增益】只问「答案会改变路线排除或方案结构」的决策，这是进树的唯一标准。\n"
    "【专家视角】参考【专家关注项】，从「这个方案要成立还缺什么」出发，不是从「表单还空着什么字段」出发。\n"
    "【阶段回执】当前轮次是第 1 轮时 ack 给空串；第 2 轮起 ack 用一句话复述已确认信息，"
    "只复述、不评价、不预告结论。\n"
    "\n"
    "下面示例里的文字只是格式示意，一个字都不许抄进你的输出：\n"
    '{"split":["<诉求一>","<诉求二>"],"primary":"L4","secondary":[],"confidence":0.0,"ack":"",'
    '"tree":[{"d":"<决策名>","dep":""},{"d":"<子决策>","dep":"<父决策名>"}],'
    '"ask":[{"key":"<决策名 2-6 字，与 tree 的 d 同名>","anchor":"<家长原话里的片段>","layer":"fact",'
    '"label":"<一句问话，30 字内>","why":"<怎么改变答案，20 字内>",'
    '"options":["<选项一>","<选项二>"],"rec":"<最可能的那个选项>","conflict":0}]}\n'
    "layer 只能是 fact 或 judge；两层的 rec 都必须落在 options 里。\n"
    "ask 的 key 与 tree 的 d 同名，下游才能把回答标回树上。\n"
    "条数：前沿有几条给几条，2—4 条，最多 6 条；判断层整轮最多 2 条。"
    "纯查定义（「X 是什么意思」、能直接查到的事实）可给空数组。"
)


# 收紧模式下只做分类：砍掉追问协议与决策树那几段，避免模型在不需要追问时
# 仍然按「前沿」思路编问题，也省掉一大截提示词。
INTENT_SYS_CLASSIFY = (
    INTENT_SYS.split("【追问协议】")[0]
    + "下面示例只示意输出格式，一个字都不许抄进输出：\n"
    '{"split":["<诉求一>"],"primary":"L4","secondary":[],"confidence":0.0,"ack":"","tree":[],"ask":[]}\n'
    "本轮只做分类与切分：tree 与 ask 一律给空数组，不要规划追问。"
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


def _json_obj(text):
    """从模型输出里取第一个 JSON 对象。有的模型（glm 系）会包 ```json 围栏。"""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    hit = re.search(r"\{[\s\S]*\}", cleaned)
    if not hit:
        return None
    try:
        return json.loads(hit.group(0))
    except Exception:
        return None


EVID_DISCIPLINE = (
    "【资料使用纪律】上面的检索资料只用于设计追问的前提、选项与推荐答案："
    "把推荐默认值落在资料对应的条件或档位上，并用资料里的口径写 why。"
    "资料已写明的事实不反问、不进选项让家长确认；只问家长能定的事这条不变。"
    "资料不足、与本题无关或缺失时按【事实自己查】【前沿为空就收手】收手，"
    "不因有资料多问，不编造资料里没有的分档、年份与条件。"
)


def _evidence_brief(evidence, cfg):
    """把检索资料裁成给判定模型看的短摘录，只留建树与定 rec 用得上的字段。

    原始 evidence 最多 8 段 × 800 字，整段塞进提示词会把 INTENT_SYS 的
    追问纪律挤掉（加角色段那次就出过骨架漂移）。资料段放 user 末尾、默认
    4 段 × 120 字，条数与字数都做成可配置，便于灰度与回滚。
    """
    ic = ((cfg.get("intent") or {}).get("evidence_for_ask") or {})
    if not ic.get("enabled", True):
        return ""
    max_items = max(0, int(ic.get("max_items", 4)))
    clip = max(0, int(ic.get("content_clip", 120)))
    lines = []
    for e in (evidence or [])[:max_items]:
        title = str(e.get("title") or "").replace("\n", " ").strip()
        year = str(e.get("year") or e.get("publish_date") or "").strip()
        content = str(e.get("content") or "").replace("\n", " ").strip()[:clip]
        lines.append("[%s] %s｜%s｜%s" % (e.get("id"), title, year or "年份未标注", content))
    return "\n".join(lines)


def intent_from_model(question, cfg, child=None, agent=None, ctx=None, evidence=None,
                      want_ask=True):
    """调模型判定。失败按 retries 重试，仍失败返回 None，由词根兜底，绝不阻塞主流程。

    ctx 是问诊状态：round（第几轮追问）、asked（已问过的槽位）、known（本会话已知）、
    answer（家长本轮对追问的回答）。有了它，模型才能执行「三次法则」和「一次一问」；
    没有它，每一轮都会当成第一次问，追问就会原地打转。

    evidence 是检索先行拿到的资料，只在本次调用的 user 末尾追加裁剪摘录，
    让类型判定与追问共用同一份事实底稿；为空时不拼这一段，行为与旧版一致。

    want_ask=False 时只判类型：提示词换成分类版，tree / ask 一律返回空数组。

    模型首字波动大、偶发网络抖动，重试一次基本能盖住；
    网关级故障（连续 503）重试也没用，交给词根兜底。
    """
    m = _intent_model(cfg)
    if not m:
        return None
    ctx = ctx or {}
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
    rnd = int(ctx.get("round") or 1)
    if rnd > 1:
        user += "\n当前是第 %d 轮追问（同一道题的连续问诊，不是新问题）。" % rnd
    known = {k: v for k, v in (ctx.get("known") or {}).items() if v}
    if known:
        user += "\n本会话已知：%s" % "；".join("%s=%s" % (k, v) for k, v in known.items())
    answer = {k: v for k, v in (ctx.get("answer") or {}).items() if v}
    if answer:
        user += "\n家长本轮回答：%s" % "；".join("%s=%s" % (k, v) for k, v in answer.items())
    tree = ctx.get("tree") or []
    if tree:
        lines = []
        for n in tree:
            tag = "已定" if n["d"] in set(str(x) for x in (ctx.get("asked") or [])) else "待定"
            lines.append("%s(%s)" % (n["d"], ("←" + n["dep"]) if n.get("dep") else "根"))
        user += "\n上一轮建的决策树：%s" % "；".join(lines)
    asked = [str(x) for x in (ctx.get("asked") or []) if str(x)]
    if asked:
        user += "\n已问过的槽位（这些不要再问）：%s" % "、".join(asked)
    if tree:
        user += ("\n请把这棵树答过的标为已定、前沿外推一层，重新算本轮前沿；"
                 "若发现树本身错了可以增删节点，但已定的节点不要删。")
    brief = _evidence_brief(evidence, cfg)
    if brief:
        user += "\n【检索资料】编号｜标题｜年份｜摘录（仅供设计前提与选项）：\n" + brief
        user += "\n" + EVID_DISCIPLINE
    msgs = [
        {"role": "system", "content": INTENT_SYS if want_ask else INTENT_SYS_CLASSIFY},
        {"role": "user", "content": user},
    ]
    # 重试的判据是「拿到合法 JSON」，不只是「拿到非空回复」。
    # 模型偶尔会吐半截 JSON（多一个逗号、字符串里夹换行），以前这种情形直接放弃，
    # 表现为这一题既没有类型判定也没有决策树，追问全空——比空回复更容易被忽略。
    obj = None
    for attempt in range(1 + m.get("retries", 1)):
        out = None
        try:
            out = _complete_with(m, msgs, max_tokens=m["max_tokens"], temperature=0,
                                 timeout=m["timeout"])
        except Exception as exc:
            LOG.warning("[T-01] 分类第 %d 次调用失败（%s）：%s", attempt + 1, m["model"],
                        str(exc)[:120])
            continue
        if not (out or "").strip():
            LOG.warning("[T-01] 分类第 %d 次调用返回空回复（%s）", attempt + 1, m["model"])
            continue
        obj = _json_obj(out)
        if isinstance(obj, dict):
            break
        LOG.warning("[T-01] 分类第 %d 次输出不是合法 JSON，尾部 %r",
                    attempt + 1, (out or "").strip()[-90:])
    # 分类失败必须留痕：静默返回 None 会让词根兜底悄悄接管，
    # 「途径」把港大题判成 L5 这类事故查不到根源就是这么来的。
    if not isinstance(obj, dict):
        LOG.warning("[T-01] 分类重试后仍无合法 JSON（%s），本次退词根判定", m["model"])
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
    asks = _parse_ask(obj, question) if want_ask else []
    # 原始条数必须留痕：追问 0 条时才分得出「模型没给」还是「结构不合格被丢了」
    raw_n = len(obj.get("ask") or [])
    if want_ask and raw_n != len(asks):
        LOG.info("[T-01] 模型追问原始 %d 条，结构校验后保留 %d 条", raw_n, len(asks))
    tree = _parse_tree(obj) if want_ask else []
    return {"primary": primary, "secondary": _filter_secondary([x for x in sec if x != primary], question),
            "confidence": conf, "split": split, "ask": asks, "tree": tree,
            "ack": str(obj.get("ack") or "").strip()[:80]}


ASK_MAX = 6   # 前沿一次问完，这里只是结构校验的硬封顶（提示词建议 2—4 条）


CERTAIN_WORDS = ("真的", "是不是", "对不对", "对吗", "靠谱", "算不算", "值不值",
                 "有必要", "来得及", "行不行", "好不好", "能不能")


def _parse_tree(obj):
    """解析决策树。tree 只做结构校验：决策名有、依赖名指向树内存在的一节。

    树是问诊的状态：下一轮把它带回去，模型才知道哪些已定、前沿推到哪了。
    依赖指向不存在的节点时不报错，只把 dep 清空——否则整条依赖链会断掉，
    模型会以为它没有前提，把下游问题提前问出来。
    """
    raw = obj.get("tree") or []
    nodes, names = [], set()
    for t in raw:
        if not isinstance(t, dict):
            continue
        d = str(t.get("d") or "").strip()
        if not d or len(d) > 16 or d in names:
            continue
        nodes.append({"d": d, "dep": str(t.get("dep") or "").strip()[:16]})
        names.add(d)
        if len(nodes) >= 8:
            break
    for n in nodes:
        if n["dep"] and n["dep"] not in names:
            LOG.info("[P-06] 决策「%s」的依赖「%s」不在树内，已清空", n["d"], n["dep"])
            n["dep"] = ""
    return nodes


def _parse_ask(obj, question=""):
    """只做结构校验，不判断追问的内容好坏。

    「追问完全用提示词」的边界就在这里：问什么、问几个、要不要给推荐答案，
    全部由 INTENT_SYS 的问诊官纪律决定；代码只保证下游渲染得出来——
    有 key、有问句、至少 2 个选项、总数不超过硬上限。

    内容级闸门（anchor 是否在原句里、是否反问事实、是否复述原句、
    是否把升学前提套到非升学题）已全部删除。它们曾经把好追问一起拦掉
    （deepseek 给的「线下（沉浸感强）/线上（时间灵活）」被判成复述），
    而模型的追问质量本来就取决于提示词，不取决于代码兜多少道闸。

    唯一的例外是「二选一题把原题问回家长」：家长问「线上还是线下」，
    模型又问「报线上班还是线下班」——这不是质量判断，而是把这道题的结论
    当成了前提，答案必然原地打转。判据只看问句是否仍是二选一句式。
    """
    out = []
    echo_choice = bool(question) and is_ab_choice(question)
    for a in (obj.get("ask") or []):
        if len(out) >= ASK_MAX:
            break
        if not isinstance(a, dict):
            continue
        key = str(a.get("key") or "").strip()
        label = str(a.get("label") or "").strip()
        opts = [str(x).strip() for x in (a.get("options") or []) if str(x).strip()][:4]
        if not key or not label or len(opts) < 2:
            LOG.info("[P-06] 丢弃结构不全的追问 | key=%r label=%r 选项=%d", key, label[:30], len(opts))
            continue
        if echo_choice and re.search(r"(还是|抑或|选哪|哪个好|怎么选)", label):
            LOG.info("[P-06] 二选一题把原题问回家长，已丢弃 | %s", label[:30])
            continue
        # 只为防 UI 撑破，不是内容判断
        if len(key) > 16 or len(label) > 80:
            LOG.info("[P-06] 丢弃超长追问 | key=%r label=%r", key, label[:30])
            continue
        layer = str(a.get("layer") or "fact").strip().lower()
        layer = "judge" if layer in ("judge", "判断", "判断层") else "fact"
        rec = str(a.get("rec") or "").strip()
        # 两层都允许推荐答案（前沿协议第四步）。判断层的 rec 是「从家长已说信息
        # 推出来的默认值」，不是替家长下判断，所以只校验它必须落在选项里。
        if rec not in opts:
            LOG.info("[P-06] 推荐答案不在选项内，已清空 | key=%r rec=%r", key[:16], rec[:20])
            rec = ""
        out.append({
            "key": key,
            "label": label,
            "anchor": str(a.get("anchor") or "").strip(),
            "why": str(a.get("why") or "").strip()[:60],
            "options": opts,
            "rec": rec,
            "layer": layer,
            "conflict": 1 if a.get("conflict") in (1, "1", True, "true") else 0,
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
        hit = cue_hit(t, question)
        if hit:
            return pick_variant(t, variant_hit(t, question, cfg)), "词根命中「%s」" % hit
    # 方案类词根要先于「句尾吗」规则：「有好的建议吗」含"建议"，不是在求证。
    # 这类词不参与上面的循环（方案类是默认类型），单独查一次。
    d0 = types.get(default_id)
    if d0:
        hit5 = cue_hit(d0, question)
        if hit5:
            return pick_variant(d0, variant_hit(d0, question, cfg)), "词根命中「%s」" % hit5
    if re.search(r"[吗么]\s*[？?!！]?\s*$", question) and not any(w in question for w in WH_WORDS):
        l1 = types.get("L1")
        if l1:
            return l1, "句尾是非问且无特指疑问词 → 归入检核/求证"
    return types.get(default_id), "词根未命中 → 归入方案类"


def _remember_intent(key, tid, why, cue, sec, ask=None, ack="", tree=None):
    """家长问题模板化程度高，同题重复问很多，缓存能省掉绝大部分分类调用。"""
    with INTENT_LOCK:
        if len(INTENT_CACHE) >= INTENT_CACHE_MAX:
            INTENT_CACHE.clear()
        INTENT_CACHE[key] = (tid, why, cue, list(sec or []), list(ask or []), ack or "",
                             list(tree or []))


def cached_ask(question):
    """取同一道题上次模型给的追问建议（判定阶段一起算出来的，不额外调用）。"""
    with INTENT_LOCK:
        cached = INTENT_CACHE.get((question or "").strip())
    return list(cached[4]) if cached else []


def cached_ack(question):
    """第一轮的回执。提示词规定第 2 轮起才给回执，第一轮应为空串。"""
    with INTENT_LOCK:
        cached = INTENT_CACHE.get((question or "").strip())
    return (cached[5] if cached and len(cached) > 5 else "") or ""


def cached_tree(question):
    """第一轮建的决策树。第 2 轮要带回去重算前沿，否则每轮都从零建树。"""
    with INTENT_LOCK:
        cached = INTENT_CACHE.get((question or "").strip())
    return list(cached[6]) if cached and len(cached) > 6 else []


def ask_next(question, cfg, child=None, agent=None, ctx=None, evidence=None):
    """第 2 轮起的追问：重新问一次模型，带上轮次、已问槽位和本轮回答。

    不复用缓存——缓存按问题原文存，同一道题的第二轮要问的东西和第一轮不一样，
    复用只会把第一轮的问句再弹一遍。代价是每轮多一次 8—17s 的判定调用。
    evidence 由 prepare 按 qid 复用第 1 轮的结果，两轮资料口径一致、不重复检索。
    """
    got = None
    try:
        got = intent_from_model(question, cfg, child, agent, ctx=ctx, evidence=evidence)
    except Exception as exc:
        LOG.warning("[P-06] 第 %s 轮追问规划失败：%s：%s",
                    (ctx or {}).get("round"), type(exc).__name__, str(exc)[:120])
    if not got:
        return [], "", []
    LOG.info("[P-06] 第 %s 轮前沿 %d 条：%s", (ctx or {}).get("round"), len(got.get("ask") or []),
             "；".join("%s(%s)" % (a["label"], a.get("layer")) for a in got.get("ask") or []) or "不追问")
    return got.get("ask") or [], got.get("ack") or "", got.get("tree") or []


def detect_intent(question, cfg, child=None, agent=None, evidence=None, got_out=None,
                  want_ask=True):
    """返回 (类型配置, 判定说明)。模型优先，词根保底，类型结果按问题缓存。

    检索先行后，追问依赖本次检索资料，不能按题缓存：evidence 非 None 时
    跳过缓存读取，把模型给的 ask/ack/tree 经 got_out 带出给 prepare，
    缓存里只留类型（chat/stream 与第 2 轮仍吃缓存，不重发模型）。
    冲突裁决另有代码兜底（plan_clarify），用的是实时档案，不吃缓存。
    """
    ic = cfg.get("intent") or {}
    if not ic.get("enabled"):
        return None, "未启用"
    types = {t["id"]: t for t in (ic.get("types") or [])}
    default_id = ic.get("default") or "L5"
    mode = ((ic.get("llm") or {}).get("mode") or "on").lower()

    key = question.strip()
    # 资料驱动的那一轮必须重新问模型：缓存按题存，同题换一批资料追问就不一样了。
    cached = None
    if evidence is None:
        with INTENT_LOCK:
            cached = INTENT_CACHE.get(key)
    if cached:
        tid, why, cue, sec, _ask, _ack = cached[:6]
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
        got = intent_from_model(question, cfg, child, agent, evidence=evidence,
                                want_ask=want_ask)
    except Exception as exc:
        LOG.warning("[T-01] 模型判定失败：%s：%s", type(exc).__name__, str(exc)[:120])

    if got:
        if isinstance(got_out, dict):
            got_out.update(got)
        tid = got["primary"]
        conf = got["confidence"]
        conf_txt = "置信 %.2f" % conf if conf is not None else "未给置信"
        if mode == "shadow":
            # 影子模式：只记日志，仍按词根结论作答，用于上线前比对
            LOG.info("[T-01] 模型判定 shadow | 模型=%s | 词根=%s | %s | 次类=%s | 切分=%s",
                     tid, rule_id, conf_txt, ",".join(got["secondary"]) or "-",
                     " / ".join(got["split"]) or "-")
            t = types.get(rule_id) or rule_t
            # 缓存只留类型：资料驱动的追问按 qid 走，不进这份按题缓存。
            _remember_intent(key, rule_id, rule_why, None, [],
                             [] if evidence is not None else got.get("ask"),
                             "" if evidence is not None else got.get("ack"),
                             [] if evidence is not None else got.get("tree"))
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
            cue = variant_hit(t, question, cfg)
            _remember_intent(key, tid, why, cue, got["secondary"] if tid == got["primary"] else [],
                             [] if evidence is not None else got["ask"],
                             "" if evidence is not None else got.get("ack"),
                             [] if evidence is not None else got.get("tree"))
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
    # 策略模式（ADR-0018）下正文小节不定，节配额无从挂靠，同 no_length_cap 处理
    # length_policy.enforce=false（默认）：不设每节/全文字数上限（放开只管正文，尾章配额仍在）。
    no_cap = _len_cap_all() or bool(intent.get("no_length_cap")) or bool(intent.get("strategy"))
    quota_lines = "；".join("%s 不少于 50 字、不超过 %d 字" % ((CN_NUM[i] if i < len(CN_NUM) else str(i + 1)), per)
                            for i in range(len(secs)))
    if intent.get("action"):
        quota_lines += "；先做一件事 ≤25 字"
    # 「下一步可以问」不再按整章限字数（ADR-0050 改成固定 3 个问句，整章 35 字装不下），
    # 只给「给您的提醒」限 35 字；问句字数在上面的尾章纪律里单独规定。
    quota_lines += "；给您的提醒 ≤35 字"
    if no_cap:
        # 实验口径（no_length_cap，ADR-0017 同批）：放弃每节配额，只保留尾章纪律
        quota_lines = ("；先做一件事 ≤25 字" if intent.get("action") else "")
        quota_lines += "；给您的提醒 ≤35 字"
    # 模型爱在结尾补一段「（注：参考[1]显示……）」，把 35 字的反问章写成 120 字。
    # 只靠配额压不住，必须明确「到这就结束」。
    # 条数（ADR-0050）：原来是「最多 2 个问句、每个不超过 20 字」——这条比类型规则里
    # 「固定 3 个」更靠后、更具体，模型一律听它，实测永远只写 2 个。现在统一成 3 个，
    # 字数也放到 40 字以内（30 字装不下「怎么判断是内容不够还是表达不够」这类问法）。
    quota_lines += ("。全文写到「下一步可以问」就结束，后面不许再有任何括注、注释、"
                    "参考文献汇总、总结语或补充说明；该章固定写 3 个问句，"
                    "每个单独成行、用「」括起来、以问号结尾，每个不超过 40 字")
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

    strategy = intent.get("strategy") or []
    if strategy:
        # 策略模式（ADR-0018，用户口径「没模板、有策略」）：思路降级成指引，
        # 正文小节由模型按材料组织、标题自拟；尾章是产品签名，仍固定。
        # sections 键留作回退：删掉 strategy 即回到模板模式。
        tail = (["## 先做一件事"] if intent.get("action") else []) \
            + ["## 给您的提醒", "## 下一步可以问"]
        steps = "\n".join("%d. %s" % (i + 1, s) for i, s in enumerate(strategy))
        struct_block = (
            "回答思路（不是章节结构——正文小节标题按内容自拟、按讲得清的方式组织，"
            "不许套固定句式；首句句式模板是唯一例外）：\n"
            "%s\n"
            "无论怎么组织，上面各步的信息一个都不能丢。\n"
            "正文之后固定尾章（产品签名，必须出现）：\n%s\n"
            % (steps, "\n".join(tail))
        )
    else:
        struct_block = ("骨架固定：按下面顺序写，标题文字可按内容微调，但不得增删章节、不得改顺序。\n%s\n"
                        % "\n".join(lines))

    if no_cap:
        # 实验口径：不设每节/全文字数与要点数上限，按材料写全。
        # 尾章配额必须保留：先做一件事是签名动作章（≤25 字），不是小作文（实测被写过 296 字）。
        # ADR-0050：这里原来写「给您的提醒、下一步可以问各 ≤35 字」——它不走 quota_lines，
        # 是独立文案，所以上面那条「固定 3 个」改完后 L5/L4（全是 strategy 模式）仍只出 2 个。
        # 现在拆开：提醒仍 ≤35 字，下一步可以问固定 3 个、每个 ≤40 字。
        tail_quota = (("先做一件事 ≤25 字；" if intent.get("action") else "")
                      + "给您的提醒 ≤35 字；下一步可以问固定写 3 个问句，"
                        "每个单独成行、用「」括起来、以问号结尾，每个 ≤40 字")
        hard_rule = ("篇幅宁全勿缺：按材料把要点写完整，不设全文与每节字数上限、每节要点数不限；"
                     "标题行必须是纯文字，不得出现任何字数说明、表情符号或括号注解。"
                     "所有章标题（含「给您的提醒」「下一步可以问」等尾章）一律用 `## 标题` 二级标题，"
                     "不得用加粗冒充标题（2026-12-11 语料 2.7 实测：加粗的尾章被 G-12 判缺失）。"
                     "（放开只管正文）尾章配额（硬要求）：%s。\n" % tail_quota)
        tail_rule = "篇幅按材料需要写全，不设全文上限；写完 3 个「下一步可以问」就收尾。\n"
    else:
        hard_rule = ("字数配额（硬要求）：%s。每节最多 3 条要点、每条不超过 25 字；"
                     "标题行必须是纯文字，不得出现任何字数说明、表情符号或括号注解；"
                     "所有章标题（含「给您的提醒」「下一步可以问」等尾章）一律用 `## 标题` 二级标题，"
                     "不得用加粗冒充标题（2026-12-11 语料 2.7 实测：加粗的尾章被 G-12 判缺失）；"
                     "写完一节先数字数，超了就删解释句，只留结论和动作。\n"
                     % quota_lines)
        tail_rule = "全文硬上限 %d 字，目标 %d—%d 字。宁可少讲一个细节，也不许超。\n" % (hi_all, lo_all, hi_all)
    # 首句句式模板（ADR-0076）：只给句式、不给可抄的内容例句——ADR-0074 实测
    # 弱措辞无效、必须给逐字句式；但把具体答案例句写进规则会被模型抄进无关回答。
    opening_txt = ""
    if opening_enabled():
        _op = str(intent.get("opening") or "").strip()
        if _op:
            # 放在 lead 之前（优先级更高）：lead 里常带大段判定/形态说明，
            # 模型容易把首句写成 lead 的复述，模板必须先生效。
            opening_txt = ("首句句式（ADR-0076，硬线，优先于下文所有首段说明）：%s\n"
                           "首句写到句号为止；背景、条件、引用编号一律从第二句开始，"
                           "禁止塞进首句。\n" % _op)
    return (
        "\n【本题类型】%s（%s）\n"
        "%s"
        "%s"
        "%s"
        "首段不超过 60 字（含首句）；首句是答案、其余是补充，不讲背景。\n"
        "%s\n"
        "%s"
        "%s"
        "%s"
        "「下一步可以问」固定写 3 个建议家长接着问我们的问题：写成家长能直接发送的原句"
        "（如「初一文言实词量要到多少才够中考？」），问出来要能推进这道题的下一步决策；"
        "禁止向家长索取信息的口吻（如「您孩子实词量是多少」——要信息走追问表单，不写进正文）；"
        "禁止「还有什么想问的吗」，也不许重复【本次已知信息】里家长已经确认过的内容。\n"
        "%s"
        % (intent.get("name"), intent.get("id"), role_txt,
           opening_txt, intent.get("lead", ""),
           rule_txt, sec_rule, struct_block, hard_rule, tail_rule)
    )


_OPENING_BANNED = ("这个问题问得好", "我们来分析一下", "取决于", "各有千秋", "因人而异",
                   "希望对您有帮助", "综上所述")


def opening_verdict(text, max_chars=30):
    """首句口径判定（ADR-0076 纯函数，G-12 与 qc_opening_check 共用）。

    返回 {"first": 首句, "len": 字数, "issues": [...]}；只在 opening_gate 开时
    由 G-12 调用——模板没启用时不该拿 30 字线去告警。
    """
    s = re.split(r"[。！？\n]", str(text or "").strip())[0].strip()
    issues = []
    if not s:
        issues.append("空回答")
    else:
        # 枚举式首句（「有 6 种组合：A、B、C…」）无法在不动列表的前提下断开，
        # 长度告警对它必定落地（2026-12-16 实测 82 字）。这种首句反而是信息密度
        # 最高的一句，放宽到 100 字，只留长度 INFO，不再报口径异常。
        enum_ = ("：" in s or ":" in s) and (s.count("、") >= 3 or s.count("+") >= 3)
        line = 100 if enum_ else max_chars
        if len(s) > line:
            issues.append("%d 字>%d" % (len(s), line))
        if any(s.startswith(b) for b in _OPENING_BANNED):
            issues.append("骑墙/过渡开头")
    return {"first": s, "len": len(s), "issues": issues}


def count_next_questions(text):
    """「下一步可以问」章里的问句条数（ADR-0050：固定 3 个，代码硬卡）。

    只数这一章到文末之间的问号数，正文其它章节的「？」不算。
    章节标题缺失返回 -1（缺失由 G-12 尾章检查单独报）。
    """
    m = re.search(r"(?m)^##\s*下一步可以问\s*$", text or "")
    if not m:
        return -1
    return len(re.findall(r"[？?]", (text or "")[m.end():]))


def tail_verdict(text, intent):
    """尾章判定（ADR-0076 抽出纯函数，G-12 与 qc_opening_check 共用）。

    返回 {"verdict": str, "missing": [...], "bold": [...], "nq": int}。
    - missing：按 `## ` 二级标题抽取后，尾章名不在场的清单；
    - bold：用 `**尾章名**` 冒充标题的清单（格式问题，单独报，不与内容缺失混谈）；
    - nq：`## 下一步可以问` 章里的问号数（-1=标题缺失）。
    """
    text = str(text or "")
    titles = [x.strip() for x in re.findall(r"(?m)^##\s*(.+)$", text)]
    need = (["先做一件事"] if (intent or {}).get("action") else []) + ["给您的提醒", "下一步可以问"]
    missing = [nm for nm in need if not any(nm in t for t in titles)]
    verdict = "尾章齐全" if not missing else "尾章缺失（%s）" % "、".join(missing)
    bold = [nm for nm in need
            if re.search(r"(?m)^\*\*\s*%s\s*\*\*" % re.escape(nm), text)]
    if bold:
        verdict += " | 尾章未用二级标题（%s）" % "、".join(bold)
    nq = count_next_questions(text)
    if nq >= 0 and nq != 3:
        verdict += " | 推荐问题 %d/3" % nq
    return {"verdict": verdict, "missing": missing, "bold": bold, "nq": nq}


def intent_postcheck(rid, intent, text, mode=None):
    """G-12 后验：章节完整性 + 字数达标。纯日志记录，不阻断流式、不提示用户。

    字数走 length_policy（R6）：enforce=false 只记录（record=false 连记录也不留），
    enforce=true 恢复达标判定；章节完整性与尾章点名不受该开关影响，照常校验。
    同时报出最长的一节：超字数往往是某一节写成了小作文，
    只看总数看不出该削哪一章。
    criteria 模式的骨架与类型骨架不同，单独按四章 / 400—700 字核对。
    """
    if not intent:
        return
    enforce = length_enforce()
    record = length_record()
    if mode == "criteria":
        heads = len(re.findall(r"(?m)^## ", text))
        n = len(text.strip())
        if heads != 4:
            verdict = "章节不符"
        elif not enforce:
            verdict = "仅记录"
        elif n > 700:
            verdict = "超 %d 字" % (n - 700)
        elif n < 400:
            verdict = "少 %d 字" % (400 - n)
        else:
            verdict = "达标"
        if verdict == "仅记录" and not record:
            return
        (LOG.info if verdict in ("达标", "仅记录") else LOG.warning)(
            "[%s] G-12 后验（criteria）| 章节 %d/4 | 字数 %d（%s）| %s",
            rid, heads, n, "仅记录" if not enforce else "要求 400—700", verdict)
        return
    if mode == "gap":
        n = len(text.strip())
        if not enforce:
            verdict = "仅记录"
        elif n > 600:
            verdict = "超 %d 字" % (n - 600)
        elif n < 300:
            verdict = "少 %d 字" % (300 - n)
        else:
            verdict = "达标"
        if verdict == "仅记录" and not record:
            return
        (LOG.info if verdict in ("达标", "仅记录") else LOG.warning)(
            "[%s] G-12 后验（gap）| 字数 %d（%s）| %s",
            rid, n, "仅记录" if not enforce else "要求 300—600", verdict)
        return
    secs = intent.get("sections") or []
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
    if intent.get("strategy"):
        # 策略模式（ADR-0018）：正文小节数不定，只核对尾章是否真的在场；字数纯记录。
        # 只数章节数不够：正文小节自拟后，两个自拟小节就能把「应 ≥2」凑够，
        # 尾章实际缺失也误报齐全（L4 冒烟抓到，L5 同代码路径一并修）。
        # ADR-0076：尾章必须用二级标题；`**尾章名**` 单独报「未用二级标题」，
        # 不与内容缺失混谈（Q1 实测：内容都在，只是加粗，原来只报「缺失」）。
        tv = tail_verdict(text, intent)
        # ADR-0050：「下一步可以问」固定 3 个。提示词只管写什么，条数在这里硬卡留痕——
        # 前端只渲染前 3 个，多写的也不会到家长眼前；少于 3 个不补（宁可少不要凑）。
        if tv["nq"] >= 0 and tv["nq"] != 3:
            LOG.warning("[%s] G-12 推荐问题条数不符：%d（应 3，前端只渲染前 3 个）",
                        rid, tv["nq"])
        # ADR-0076：首句口径留痕（模板启用时才判 30 字线；不阻断、不重试）。
        # 只判配了 opening 模板的类型（L1/L2/L4）——L3/L5 本批不加模板（ADR-0076），
        # 首句自由发挥，拿 30 字线卡它们是告警噪声（2026-12-10 L5 四题实测误报）。
        opening_issues = []
        if opening_enabled() and intent.get("opening"):
            try:
                _omax = int(intent.get("opening_max") or 30)
            except Exception:
                _omax = 30
            ov = opening_verdict(text, _omax)
            opening_issues = ov["issues"]
            if opening_issues:
                LOG.warning("[%s] G-12 首句口径：%s（首句=%s）", rid,
                            "、".join(opening_issues), ov["first"][:40])
                tv["verdict"] += " | 首句%s" % "、".join(opening_issues)
        ok = not tv["missing"] and not tv["bold"] and not opening_issues
        (LOG.info if ok else LOG.warning)(
            "[%s] G-12 后验（strategy）| 章节 %d | 字数 %d | 最长节 %s | %s",
            rid, heads, n, longest, tv["verdict"])
        return
    # 期望章节 = 正文章节 +（先做一件事）+ 给您的提醒 + 下一步可以问
    expect = len(secs) + (1 if intent.get("action") else 0) + 2
    if heads != expect:
        verdict = "章节不符"
    elif not enforce:
        verdict = "仅记录"
    elif n > hi:
        verdict = "超 %d 字" % (n - hi)
    elif n < lo:
        verdict = "少 %d 字" % (lo - n)
    else:
        verdict = "达标"
    if verdict == "仅记录" and not record:
        return
    msg = ("[%s] G-12 后验 | 章节 %d/%d | 字数 %d（%s）| 最长节 %s | %s"
           % (rid, heads, expect, n, "仅记录" if not enforce else "要求 %d—%d" % (lo, hi),
              longest, verdict))
    # 不达标进 WARNING：字数失控和模型漏章节是两类不同的问题，翻 info 日志看不出来
    # （enforce=false 时字数不再判定，只有章节不符仍会进 WARNING）
    (LOG.info if verdict in ("达标", "仅记录") else LOG.warning)(msg)
