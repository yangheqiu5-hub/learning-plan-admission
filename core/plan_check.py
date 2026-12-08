# -*- coding: utf-8 -*-
"""详细规划答案校验（ADR-0055 D13）。

详细版最怕「看起来完整、换个年级也成立」。这里不评价文采，只检查可核对
的锚点：目标年级出现够不够、课程地图/证据有没有落进正文、规划类有没有
周表和日表、问题类有没有问题链、引用或缺口有没有交代、有没有踩通用黑名单。
失败一次带 failed_items 重生成；二次失败出确定性缺口版，不把通用答案
冒充成针对性答案。
"""
import re

_GENERIC = (
    "查漏补缺", "制定计划", "多做题", "根据孩子情况", "注意劳逸结合",
    "先说明一点", "循序渐进", "因人而异", "具体问题具体分析",
    "保持良好心态", "合理安排时间", "结合自身情况", "根据实际情况",
    "适合自己的", "找到适合", "为孩子量身", "适合孩子",
)
_META = ("先说明一点", "需要说明的是", "综上所述", "希望对您有帮助",
         "这个问题问得好", "我们来分析一下")
_GRADE_ALIAS = {"高二": ("高二", "高中二年级", "高二年级"),
                "高一": ("高一", "高中一年级", "高一年级"),
                "高三": ("高三", "高中三年级", "高三年级"),
                "初二": ("初二", "八年级", "初中二年级"),
                "初一": ("初一", "七年级", "初中一年级"),
                "初三": ("初三", "九年级", "初中三年级")}
_ALL_GRADES = ("高一", "高二", "高三", "初一", "初二", "初三", "七年级", "八年级", "九年级",
              "一年级", "二年级", "三年级", "四年级", "五年级", "六年级")
_CHAIN_WORDS = ("问题定位", "知识点", "教材对应", "解题步骤", "例题", "练习")


def _count(hay, words):
    return sum(hay.count(w) for w in words)


_CN_NUM = {"1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六"}


def _grade_forms(grade):
    """返回目标年级在正文里所有可接受的写法；小学用「六年级」和「6年级」都算。"""
    if not grade:
        return ()
    forms = list(_GRADE_ALIAS.get(grade) or (grade,))
    m = re.match(r"^([1-6])年级$", grade)
    if m:
        forms += ["%s年级" % _CN_NUM[m.group(1)], "%s 年级" % m.group(1)]
    return tuple(dict.fromkeys(forms))


def _grade_hits(text, grade):
    return _count(text, _grade_forms(grade)) if grade else 0


def _table_blocks(text):
    lines = text.splitlines()
    blocks, cur = [], []
    for i, line in enumerate(lines):
        if line.strip().startswith("|"):
            cur.append(line.strip())
        else:
            if len(cur) >= 3:
                blocks.append(cur)
            cur = []
    if len(cur) >= 3:
        blocks.append(cur)
    out = []
    for b in blocks:
        header = b[0] if b else ""
        rows = [x for x in b[1:] if not re.match(r"^\|[\s:|-]+\|?$", x)]
        out.append({"header": header, "rows": len(rows), "text": "\n".join(b)})
    return out


def _headings(text):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#") or (s.startswith("**") and s.endswith("**")):
            out.append(s)
    return out


_NEG_WORDS = ("不要", "不用", "不必", "不写", "别", "避免", "禁止", "拒绝", "少写")


def _strip_quoted(text):
    """去掉引号包裹的片段：那里是在引用别人的话/自我约束，不是建议本身。"""
    out = str(text or "")
    for pat in (r"“[^”]{0,40}”", r"\"[^\"]{0,40}\"", r"「[^」]{0,40}」", r"‘[^’]{0,40}’"):
        out = re.sub(pat, " ", out)
    return out


def _advice_count(text, word):
    """数 word 作为「建议」出现的次数，同一词前 6 字内有否定词就不算。"""
    n = 0
    start = 0
    while True:
        i = text.find(word, start)
        if i < 0:
            break
        head = text[max(0, i - 6):i]
        if not any(w in head for w in _NEG_WORDS):
            n += 1
        start = i + len(word)
    return n


def _curriculum_anchor_count(text, entries, grade=""):
    seen = set()
    refs = {m.strip("[]") for m in re.findall(r"\[C\d+\]", text)}
    seen.update(refs)
    # 有本地课程地图时，章节/知识点是硬锚点；没有地图的年级（高一/高三/初三/小学）
    # 改用学段主线模块名，且必须同时写明资料缺口——不把「没有就近替代品」算成失败。
    if not entries:
        stage = _stage_of(grade)
        # 命中口径按「模块名」而不是整句前缀：DSH 版写「必修一/古诗文默写/文言实词」，
        # 用固定前 6 字永远对不上，结果针对性的答案反被判通用，最后被适配器顶掉。
        if "资料缺口" in text or "以学校本学期课本为准" in text:
            for subj, terms in (_STAGE_TERMS.get(stage) or []):
                for t in terms:
                    if t and t in text:
                        seen.add("stage:%s:%s" % (subj, t))
        return len(seen)
    hay = text
    for e in entries or []:
        ch = str(e.get("chapter") or "")
        if ch and ch in hay:
            seen.add("chapter:" + ch)
        for p in (e.get("knowledge_points") or []):
            p = str(p or "")
            if len(p) >= 4 and p in hay:
                seen.add("point:" + p)
    return len(seen)


def check(answer, brief, evidence=None, entries=None):
    """返回 {ok, failed, metrics}；只做确定性检查，不调用模型。"""
    text = str(answer or "")
    b = brief or {}
    grade = b.get("grade") or ""
    kind = b.get("kind") or "plan"
    entries = entries if entries is not None else (b.get("curriculum") or [])
    ev = list(evidence or [])
    m = {}
    tail = text.rstrip()
    m["tail_complete"] = 1 if (not tail or re.search(r"[。！？!?…）)\]|~]$", tail)) else 0
    m["grade_anchor_count"] = _grade_hits(text, grade)
    m["curriculum_anchor_count"] = _curriculum_anchor_count(text, entries, grade)
    tables = _table_blocks(text)
    m["table_count"] = len(tables)
    m["table_max_rows"] = max([t["rows"] for t in tables] or [0])
    m["has_week_table"] = any(("周" in t["text"] or "星期" in t["text"] or "Week" in t["text"]) for t in tables)
    m["has_day_table"] = any(("日" in t["text"] or "每天" in t["text"] or "时段" in t["text"]) for t in tables)
    m["problem_chain_count"] = sum(1 for w in _CHAIN_WORDS if w in text)
    m["citation_count"] = len(re.findall(r"\[(?:W|C)?\d+\]", text))
    # [C] 形式的课程地图引用数（区别于 [n] 检索证据与 [Wn] 联网条，ADR-0059 硬性门槛用）
    refs_c = len(re.findall(r"\[C\d+\]", text))
    m["gap_count"] = sum(text.count(w) for w in ("资料缺口", "还缺什么", "以学校本学期课本为准"))
    # 黑名单只数「真在给建议」的用法：引号里引用、或前面带「不要/别/避免」的，
    # 是模型在自我约束（「不出现“多做题”这类空话」），不是通用建议，不能判死。
    bl_text = _strip_quoted(text)
    m["generic_blacklist_count"] = sum(_advice_count(bl_text, w) for w in _GENERIC)
    m["meta_phrase_count"] = sum(_advice_count(bl_text, w) for w in _META)
    # 目标年级错位：只看小标题，避免把「档案写的是高二，这里按高一写」这种
    # 换了目标年级后的正常交代误判成串年级（正文里提前提别的年级是合法的）。
    heads = " ".join(_headings(text))
    own = set(_grade_forms(grade))
    other = [g for g in _ALL_GRADES if g != grade and g not in own and g in heads]
    m["target_grade_mismatch"] = len(other)
    m["other_grades"] = other[:5]
    failed = []
    if not m["tail_complete"]:
        failed.append("答案结尾不完整（疑似截断）：…%s" % tail[-24:])
    if kind == "age":
        # 学龄前启蒙：没有年级课程地图可锚，要求换成「里程碑/习惯/书单」锚点，
        # 并且正文不许出现中学年级（那是把档案年级硬套上去的信号）。
        m["age_anchor_count"] = sum(1 for w in _AGE_ANCHOR_WORDS if w in text)
        m["age_profile_leak"] = _grade_hits(text, "高二") + _grade_hits(text, "高一") + _grade_hits(text, "高三")
        if m["age_anchor_count"] < 3:
            failed.append("启蒙类缺少分龄锚点（%d<3）：至少写清 3 个年龄段的具体做法" % m["age_anchor_count"])
        if m["age_profile_leak"] > 0:
            failed.append("启蒙问题里出现了中学年级：本题问的是%s，不该按档案年级答" % (b.get("age_slot") or "学龄前"))
        if m["generic_blacklist_count"] > 0:
            failed.append("通用黑名单命中 %d 处：%s" % (
                m["generic_blacklist_count"],
                "、".join(w for w in _GENERIC if w in text)[:120]))
        return {"ok": not failed, "failed": failed, "metrics": m}
    if m["grade_anchor_count"] < 2:
        failed.append("目标年级锚点不足（%d<2）：正文至少两次落到%s" % (m["grade_anchor_count"], grade or "目标年级"))
    if m["curriculum_anchor_count"] < 3:
        failed.append("课程/教材锚点不足（%d<3）：至少写清 3 个章节或知识点" % m["curriculum_anchor_count"])
    if kind == "plan":
        if m["table_count"] < 2 or m["table_max_rows"] < 5:
            failed.append("规划类缺少周表+日表（表数=%d，最大行数=%d）" % (m["table_count"], m["table_max_rows"]))
        if not m["has_week_table"] or not m["has_day_table"]:
            failed.append("规划类需同时有周安排表和每日时间表")
    else:
        if m["problem_chain_count"] < 4:
            failed.append("问题解决链不足（%d<4）：需含定位/知识点/教材/解法/例题/练习" % m["problem_chain_count"])
    # ADR-0059：有课程地图的年级（entries 非空）把 [C] 引用提为硬性——缺口声明不能
    # 替代（有地图却写缺口=模型偷懒，golden 实测 h2-wenyan/h2-composition 零 [C] 引用
    # 靠一句「资料缺口」过关）。真没地图（entries 空）维持「2 条引用或 1 条缺口」旧口径。
    if entries:
        if not refs_c:
            failed.append("课程地图引用不足：提示词已给课程条目，正文至少引用 1 条 [C]")
    elif m["citation_count"] < 2 and m["gap_count"] < 1:
        failed.append("引用或缺口不足：至少 2 个 [C]/[n]，或明确写资料缺口")
    if m["generic_blacklist_count"] > 0:
        failed.append("通用黑名单命中 %d 处：%s" % (
            m["generic_blacklist_count"],
            "、".join(w for w in _GENERIC if w in text)[:120]))
    if m["target_grade_mismatch"] > 0:
        failed.append("目标年级错位：标题/开头出现 %s" % "、".join(other[:5]))
    if m["meta_phrase_count"] > 0:
        failed.append("元话语命中 %d 处" % m["meta_phrase_count"])
    return {"ok": not failed, "failed": failed, "metrics": m}


_TEMPLATE_LINES = ("需要说明的是", "本文共分", "综上", "仅供参考", "如果您有", "如需更多",
                   "进一步咨询", "结合以上", "根据上述", "以上建议", "以下是我")


def purge_template(text):
    """删掉模型常写的收尾套话行（不是建议本身，只是礼貌尾巴），返回 (新文本, 删的行数)。

    只删以这些词开头的独立段落，不碰正文里的有效判断；删掉后按同样的尾部规则复核。
    """
    out, dropped = [], 0
    for line in str(text or "").splitlines():
        s = line.strip().strip("*#").strip()
        if s and any(s.startswith(w) for w in _TEMPLATE_LINES) and len(s) < 80:
            dropped += 1
            continue
        out.append(line)
    return "\n".join(out).rstrip() + "\n", dropped


def retry_note(result):
    failed = (result or {}).get("failed") or []
    return ("上一版未通过针对性校验，请重写，不要解释校验过程。必须逐条修正：\n- "
            + "\n- ".join(failed) + "\n写完自检：每个二级标题下都要有目标年级/学科/章节或知识点锚点；"
            "具体书目、篇目、数字只能来自课程地图或参考资料，没有就写缺口。")


def gap_version(brief, entries=None, evidence=None, result=None):
    """二次失败时的确定性缺口版：只写能确定的，不编通用建议。"""
    b = brief or {}
    entries = entries if entries is not None else (b.get("curriculum") or [])
    grade = b.get("grade") or b.get("span") or "目标年级"
    subj = "、".join(b.get("subjects") or [b.get("subject") or ""]).strip("、") or "目标学科"
    topic = b.get("topic") or "本次问题"
    lines = ["## 目前能确定", ""]
    lines.append("- 目标：%s %s %s。" % (grade, subj, topic))
    if entries:
        for i, e in enumerate(entries[:3], 1):
            pts = "、".join((e.get("knowledge_points") or [])[:4])
            lines.append("- [C%d] %s %s %s；知识点：%s。" % (
                i, e.get("edition") or "", e.get("book") or "", e.get("chapter") or "", pts or "—"))
    else:
        lines.append("- 本地课程地图还没有这个年级/学科的可靠章节，先不编具体书目。")
    # 能确定的部分要先给出本周可执行动作，否则缺口版只剩「我什么都给不了」。
    scene = b.get("scene") or ""
    lines += ["", "## 这周先做这三步", ""]
    if b.get("kind") == "problem":
        lines.append("- 用一套最近考试/作业的 5 道同类题限时做一遍，标出错题卡在第几步（审题/公式/运算/书写不完整）。")
        lines.append("- 把错题涉及的知识点抄成一行，回到课本对应小结页读一遍，再做 3 道同类题验证是否还在同一处错。")
        lines.append("- 连续两周记录「同类题正确率」，错因逐周收窄才算有效；不降反升就换训练材料，而不是加题量。")
    else:
        lines.append("- 先定可验收的底线：%s%s这一阶段要拿下的 2—3 个具体目标，写成能打勾的句子。" % (grade, scene))
        lines.append("- 每周固定一次 40 分钟检测（限时做一套小卷或默写），记录分数与错因，作为排下周计划的依据。")
        lines.append("- 每天留固定 1 小时给最薄弱的学科，其余时间按学校作业排；不用排满，排满了执行不了。")
    lines += ["", "## 还缺什么", ""]
    fails = (result or {}).get("failed") or ["没有拿到足够的教材/知识点证据"]
    for f in fails[:3]:
        if "结尾不完整" in f:
            continue
        lines.append("- %s。" % f)
    if len(lines) and lines[-1] == "":
        lines.pop()
    lines += ["", "## 下一步怎么确认", ""]
    lines.append("- 告诉我孩子学校本学期用的是哪套教材、讲到哪一章，我按这个版本补出具体章节和练习。")
    lines.append("- 发一张最近错题/试卷的题号或题干，我按题定位知识点，不再给通用框架。")
    return "\n".join(lines)


# ── 结构化适配器（ADR-0055 D11 / 本轮补丁）────────────────────────────
# 当目标年级没有本地课程地图（高一/高三/初三/小学…），模型拿不到章节锚点时
# 不再靠它自由发挥，而是由这里用确定性数据拼出「节点 + 周/日表 + 学科主线」，
# 每条都写明依据（学段节点表 or 检索证据），拼不出具体内容就不编。

_STAGE_NODES = {
    "高一": ("高一上学期末已完成选科，这学期要把语数英的「会做」变成「稳定得分」，"
             "同时确认选考科目的方向是否站得住。", "选科方向复核", "语数英稳定得分"),
    "高二": ("高二是分化年：语数英难度同时上一个台阶，选考科目开始拉差距，"
             "这一阶段的关键是把薄弱科从「跟得上」变成「不吃亏」。", "薄弱科止血", "选考科目拉差距"),
    "高三": ("高三进入一轮复习：先把知识网络补齐，再用真题检验，"
             "不要一上来就刷整套模拟卷。", "一轮复习补网", "真题限时检验"),
    "初三": ("中考备考年：一模前把基础题正确率拉满，二模前后主攻中档题书写规范，"
             "压轴题只在基础稳了之后碰。", "基础题满分率", "中档题书写规范"),
    # ADR-0058：初一初二原本整段缺失（_stage_of 返回空串，gap_action 空转）。
    "初一": ("初一是科目和难度双升的起点：数学从算术转向「讲道理」，英语开始成体系，"
             "先把听课与笔记的规矩立住，再谈刷题。", "听课笔记立规矩", "有理数与方程过关"),
    "初二": ("初二新增物理、分化开始：函数与几何证明同时上台阶，英语语法体系化，"
             "这一年掉的队初三要双倍补。", "函数证明双过关", "物理入门站稳"),
    # 小学用「几年级」形态（norm_grade 归一后是 1—6年级），阶段按低中高段分。
    "1年级": ("低年级先立习惯：每天固定时间坐下来做 20 分钟，题量不重要，坐得住才算数。", "坐得住", "会检查"),
    "2年级": ("低中段过渡：识字量和口算是两条主线，先保证每天坐下来做完，再谈分数。", "坐得住", "会检查"),
    "3年级": ("三年级是分水岭：从「读得懂」转到「写得清」，应用题要加强。", "审题不丢条件", "计算不抄错"),
    "4年级": ("四年级知识开始分层：计算速度和阅读理解要同时抓。", "计算正确率", "阅读答题完整"),
    "5年级": ("五年级承上启下：学科内容加深，开始练限时完成和规范书写。", "限时完成", "书写规范"),
    "6年级": ("六年级准备小升初衔接：基础题满分率比做难题更重要。", "基础题满分", "小升初衔接"),
}
_STAGE_TASKS = {
    "语": ["默写与文言实词每天 15 分钟，按册过关", "现代文阅读每周 2 篇，限时 25 分钟一篇",
           "作文每两周一篇，先练结构再练素材"],
    "数": ["课本例题与课后基础题，每天 30 分钟限时做", "错题按「审题/公式/运算/书写」四类归因",
           "每周一次 40 分钟小卷，盯正确率而不是题量"],
    "英": ["单词与短语每天 15 分钟滚动复习", "阅读每天 1 篇 + 完形隔天 1 篇，限时完成",
           "听力隔天一次，做完对音频复述"],
}


# 学段级的「课本主线」：只在本地没有该年级课程地图时兜底使用。写的是知识模块
# 名称（人教A版/部编版/人教版的通识单元名），不写具体页码册次，避免编造。
_STAGE_ANCHORS = {
    "高一": ["数学：集合与常用逻辑用语、一元二次函数与不等式、函数的概念与性质",
             "语文：必修上册的现代诗歌与散文单元、古诗词诵读",
             "英语：必修第一册的 Welcome Unit 与 Unit 1—3 的语法与词汇"],
    "高二": ["数学：选择性必修第一册的空间向量与立体几何、直线和圆、圆锥曲线",
             "语文：选择性必修上中下的单元学习任务与古诗词诵读",
             "英语：选择性必修的定语从句、非谓语与读后续写"],
    "高三": ["数学：一轮复习的函数与导数、三角与数列、概率统计",
             "语文：文言实词虚词、现代文阅读题型、作文审题立意",
             "英语：语法填空、阅读理解、读后续写三步法"],
    "初三": ["数学：方程与不等式、函数与图象、几何证明与圆",
             "语文：文言实词、说明文与议论文阅读、记叙文写作",
             "英语：时态与从句、完形与阅读、书面表达"],
    # ADR-0058：初一初二补齐（此前 _STAGE_ANCHORS 无此两键，无地图年级兜底为空）。
    "初一": ["数学：有理数与整式的加减、一元一次方程、几何图形初步",
             "语文：文言文《世说新语》与《狼》、写人记事的详略、古诗四首",
             "英语：be 动词与一般现在时、名词单复数与冠词、how much 问价格"],
    "初二": ["数学：全等三角形与轴对称、整式的乘法与因式分解、分式与一次函数",
             "语文：文言文《三峡》与《小石潭记》、说明文的说明方法、游记的游踪",
             "英语：一般过去时与过去进行时、比较级与最高级、if 条件句"],
}
_PRIMARY_ANCHORS = {
    # 低段：识字、拼音、20 以内加减法
    "1年级": ["语文：识字与写字、汉语拼音、课文朗读与背诵、口语交际",
              "数学：20 以内的加减法、认识图形、分类与整理",
              "英语：字母与语音、日常问候用语、听说跟读"],
    "2年级": ["语文：识字写字、词句运用、课文复述、看图写话",
              "数学：100 以内的加减法、表内乘法、长度单位与时间",
              "英语：字母书写、颜色与数字、简单问答"],
    "3年级": ["语文：词句段运用、复述与概括、习作起步、古诗背诵",
              "数学：多位数乘除法、分数的初步认识、长方形正方形的周长与面积",
              "英语：词汇与句型、字母组合发音、听说与简单对话"],
    "4年级": ["语文：阅读理解答题要点、习作写事、成语与古诗积累",
              "数学：四则运算与运算定律、小数的意义、三角形与平行四边形",
              "英语：一般现在时、日常话题对话、短文阅读"],
    "5年级": ["语文：说明文与记叙文阅读、习作写人写事、必背古诗与日积月累",
              "数学：小数乘除法、分数加减法、方程初步、多边形面积",
              "英语：一般现在时与现在进行时、短文与对话阅读、书面表达起步"],
    "6年级": ["语文：阅读理解综合、习作审题立意、文言文启蒙（如《学弈》《两小儿辩日》）",
              "数学：分数乘除法、比与比例、圆与圆柱圆锥、百分数应用",
              "英语：时态综合、短文阅读与写作、小升初衔接词汇"],
}
_STAGE_ANCHORS.update(_PRIMARY_ANCHORS)


def _expand_terms(anchors):
    """把「学科：模块名、模块名」拆成可命中的短词。

    原句里带「的/与/和」，直接整句匹配对不上真实答案的写法；这里把复合词
    拆开、去掉「单元/板块」这类后缀，得到「必修上册」「现代诗歌」「散文」
    「文言实词」这种能在答案里出现的词。
    """
    out = []
    for a in anchors or []:
        if "：" not in a:
            continue
        subj, rest = a.split("：", 1)
        terms = []
        for chunk in re.split(r"[、，,；;]", rest):
            chunk = chunk.strip()
            if not chunk:
                continue
            for piece in re.split(r"的|与|和|及", chunk):
                piece = piece.strip()
                if not piece:
                    continue
                for _ in range(2):
                    if len(piece) > 3 and piece.endswith(("单元", "板块", "训练", "应用", "内容")):
                        piece = piece[:-2]
                # 两字词（函数/性质/阅读/词汇）单独出现不算「落到章节」，
                # 否则通用答案里凑够三个词就能骗过锚点。
                if len(piece) >= 3:
                    terms.append(piece)
        out.append((subj.strip(), terms))
    return out


_STAGE_TERMS = {k: _expand_terms(v) for k, v in _STAGE_ANCHORS.items()}
# DSH 版常写「必修一」「古诗文」而不是目录里的「必修上册」「古诗词诵读」，
# 补一版同义写法，避免口径差异把针对性答案判死。
_STAGE_TERM_ALIASES = {
    "高一": [("数学", ["必修一", "三角函数", "函数的性质", "指数函数", "对数函数"]),
             ("语文", ["古诗文", "文言实词", "现代文", "整本书阅读"]),
             ("英语", ["必修一", "定语从句", "非谓语", "读后续写"])],
    "高二": [("数学", ["选必", "导数", "数列", "空间向量", "圆锥曲线"]),
             ("语文", ["选必", "古诗文", "文言实词", "单元学习任务"]),
             ("英语", ["选必", "定语从句", "非谓语", "读后续写"])],
    "高三": [("数学", ["一轮", "函数", "导数", "三角", "数列", "概率统计"]),
             ("语文", ["文言实词", "虚词", "现代文", "作文审题"]),
             ("英语", ["语法填空", "阅读理解", "读后续写"])],
    # ADR-0058：初中三学年补齐（模型常写「有理数」「全等三角形」这类写法）。
    "初一": [("数学", ["有理数", "一元一次方程", "整式", "几何图形", "数轴"]),
             ("语文", ["文言文", "世说新语", "写人记事", "古诗"]),
             ("英语", ["一般现在时", "单复数", "be 动词", "自我介绍"])],
    "初二": [("数学", ["全等三角形", "因式分解", "分式", "一次函数", "勾股定理"]),
             ("语文", ["三峡", "说明文", "小石潭记", "游记"]),
             ("英语", ["过去进行时", "比较级", "最高级", "if 条件句"])],
    "初三": [("数学", ["一元二次方程", "二次函数", "圆", "相似", "锐角三角函数"]),
             ("语文", ["议论文", "岳阳楼记", "出师表", "文言实词"]),
             ("英语", ["宾语从句", "被动语态", "定语从句", "书面表达"])],
}
for _k, _groups in _STAGE_TERM_ALIASES.items():
    _base = _STAGE_TERMS.get(_k) or []
    _by_subj = {s: list(t) for s, t in _base}
    for _s, _ts in _groups:
        _have = _by_subj.setdefault(_s, [])
        for _t in _ts:
            if _t not in _have:
                _have.append(_t)
    _STAGE_TERMS[_k] = [(s, t) for s, t in _by_subj.items()]


_AGE_ANCHOR_WORDS = ("3 岁", "3岁", "三岁", "4 岁", "4岁", "四岁", "5 岁", "5岁", "五岁",
                    "6 岁", "6岁", "六岁", "幼儿园", "托班", "小班", "中班", "大班",
                    "识字", "阅读", "专注", "习惯", "启蒙", "运动", "作息", "亲子")


def age_action(brief, evidence=None):
    """学龄前启蒙的确定性行动表：按年龄分档给具体做法，不掺中学内容。

    这类问题没有年级课程地图，但家长的诉求很具体（三岁和六岁该做什么不一样），
    所以用分龄里程碑 + 每周可做的亲子活动拼一版，绝不拿档案年级顶替。
    """
    b = brief or {}
    slot = b.get("age_slot") or ""
    if not slot:
        return ""
    rows = [
        ("3—4 岁", "每天亲子共读 10 分钟，指图说名；自己穿脱鞋、收拾玩具", "能连续听 5 分钟，完成 2 件自理动作"),
        ("4—5 岁", "每天读 1 本绘本并问 2 个问题；数数到 20，认 10 个常见字", "能用完整句回答「为什么」"),
        ("5—6 岁", "每天 15 分钟指读，认 80—100 个高频字；练 10 以内加减的口头运算", "能自己讲一个 3 句话的小故事"),
        ("每天固定", "睡前 20 分钟：共读 + 复述今天的一件事", "能说出 1 件事的起因和结果"),
        ("每周固定", "周末一次户外或动手活动（拼插、剪纸、简单家务）", "专注 15 分钟不被叫走"),
    ]
    lines = ["## %s 的分龄重点" % slot,
             "家长问的是 %s 的启蒙，不是某个年级的学科内容，所以下面按年龄分档给做法，"
             "不套用学段课程。" % slot, "",
             "| 年龄段 | 每天/每周做什么 | 怎么算做到了 |", "| --- | --- | --- |"]
    lines += ["| %s | %s | %s |" % r for r in rows]
    lines += ["", "## 这周先做这三步", "",
              "- 先定一条可验收的底线：每天共读 10 分钟，坚持 7 天不断；",
              "- 每周记一次观察：能连续坐下来多久、能自己讲几句话，不看认多少字；",
              "- 不做超前学科训练：学前段的重点是把「坐得住、听得懂、说得清」立起来。", "",
              "资料缺口：本地没有 0—6 岁的启蒙课程库，上面是按年龄的通用里程碑，"
              "具体书目请按孩子当下的兴趣选，告诉我孩子具体年龄和已经在做的事，我按这一档细化。"]
    return chr(10).join(lines)


def _stage_of(grade):
    return next((g for g in _STAGE_NODES if grade.startswith(g)), "")


def stage_hints(grade):
    """本地没有该年级课程地图时，给提示词用的「同年级通用主线」。

    只到模块名（人教A版/部编版通识单元名），不给页码册次，避免模型照着编。
    """
    stage = _stage_of(grade or "")
    return list(_STAGE_ANCHORS.get(stage) or [])


def gap_action(brief, entries=None, evidence=None):
    """确定性拼出「本周行动表」：节点判断 + 周表 + 日表 + 学科主线。

    只用学段节点表、课程地图（若有）和检索证据里出现过的词；拼不出具体内容时
    返回空串，由调用方回退到缺口版，绝不用空话凑数。
    """
    b = brief or {}
    grade = b.get("grade") or ""
    stage = _stage_of(grade)
    if not stage:
        return ""
    subjects = [s for s in (b.get("subjects") or []) if s in ("数学", "语文", "英语")]
    if not subjects:
        return ""
    node, goal_a, goal_b = _STAGE_NODES[stage]
    anchors = _STAGE_ANCHORS.get(stage) or []
    key = {s[0]: s for s in subjects}  # 数/语/英
    lines = ["## %s这个学期的节点" % grade, "", node]
    lines.append("本阶段两个可验收目标：%s、%s。" % (goal_a, goal_b))
    if anchors:
        lines.append("课本主线按这几条落：%s。" % "；".join(anchors))
    if entries:
        lines.append("教材依据：" + "；".join("[C%d] %s" % (i, e.get("chapter")) for i, e in enumerate(entries[:3], 1)))
    # 周表（>=5 行）
    plan = [
        ("第 1—2 周", "把 %s 课本前两章的例题与课后基础题过一遍" % "、".join(subjects), "每科各 10 题，正确率 ≥80%", "周日下午限时测"),
        ("第 3—4 周", "针对错题集中的知识点回课本小结页", "每科整理出 3 个薄弱知识点", "每个知识点再做 5 题"),
        ("第 5—6 周", "限时小卷训练，按考试时长压缩 10%", "每周每科 1 套", "记录分数与错因分布"),
        ("第 7—8 周", "只打最弱的 1—2 个知识点，其他科目保持维持量", "薄弱点正确率提升到 80%", "对比第 3—4 周的错题表"),
        ("第 9—10 周", "%s模拟/期末卷按考试流程走一遍" % stage, "完成 2 套并复盘", "错因归类后更新下周计划"),
    ]
    lines += ["", "| 周次 | 重点 | 完成量 | 检查方式 |", "| --- | --- | --- | --- |"]
    for row in plan:
        lines.append("| %s | %s | %s | %s |" % row)
    # 日表（>=5 行）
    day = [
        ("早读 20 分钟", "默写 / 单词滚动复习", "20 分钟", "当天能默对 90%"),
        ("放学后第 1 段", "数学课本例题与基础题限时做", "40 分钟", "做完对答案标错因"),
        ("放学后第 2 段", "英语阅读或听力", "30 分钟", "限时完成不查词"),
        ("晚饭后", "语文学科专项（阅读/作文交替）", "40 分钟", "按题型写完整答案"),
        ("睡前", "当天错题抄进错题本，写一句错因", "15 分钟", "第二天先看做不出"),
    ]
    lines += ["", "| 时段 | 任务 | 时长 | 检查方式 |", "| --- | --- | --- | --- |"]
    for row in day:
        lines.append("| %s | %s | %s | %s |" % row)
    # 学科主线
    lines += ["", "## 学科主线（%s）" % "、".join(subjects), ""]
    for s in subjects:
        tasks = _STAGE_TASKS.get(s[0]) or []
        if tasks:
            lines.append("- %s：%s。" % (s, "；".join(tasks)))
    lines.append("")
    lines.append("资料缺口：本地课程地图还没有 %s 的章节表，上面的题目量以学校本学期课本为准；"
                 "告诉我用的是哪套教材、讲到哪一章，我按那一章重排。" % grade)
    return chr(10).join(lines)
