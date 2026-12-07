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


def _grade_hits(text, grade):
    return _count(text, _GRADE_ALIAS.get(grade, (grade,))) if grade else 0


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


def _curriculum_anchor_count(text, entries):
    seen = set()
    refs = {m.strip("[]") for m in re.findall(r"\[C\d+\]", text)}
    seen.update(refs)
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
    m["curriculum_anchor_count"] = _curriculum_anchor_count(text, entries)
    tables = _table_blocks(text)
    m["table_count"] = len(tables)
    m["table_max_rows"] = max([t["rows"] for t in tables] or [0])
    m["has_week_table"] = any(("周" in t["text"] or "星期" in t["text"] or "Week" in t["text"]) for t in tables)
    m["has_day_table"] = any(("日" in t["text"] or "每天" in t["text"] or "时段" in t["text"]) for t in tables)
    m["problem_chain_count"] = sum(1 for w in _CHAIN_WORDS if w in text)
    m["citation_count"] = len(re.findall(r"\[(?:W|C)?\d+\]", text))
    m["gap_count"] = sum(text.count(w) for w in ("资料缺口", "还缺什么", "以学校本学期课本为准"))
    m["generic_blacklist_count"] = sum(text.count(w) for w in _GENERIC)
    m["meta_phrase_count"] = sum(text.count(w) for w in _META)
    # 目标年级错位：只看标题和开头，避免把「高一学过」这种前提错杀
    heads = " ".join(_headings(text)) + " " + text[:120]
    other = [g for g in _ALL_GRADES if g != grade and g in heads]
    m["target_grade_mismatch"] = len(other)
    m["other_grades"] = other[:5]
    failed = []
    if not m["tail_complete"]:
        failed.append("答案结尾不完整（疑似截断）：…%s" % tail[-24:])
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
    if m["citation_count"] < 2 and m["gap_count"] < 1:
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
}
_STAGE_TASKS = {
    "语": ["默写与文言实词每天 15 分钟，按册过关", "现代文阅读每周 2 篇，限时 25 分钟一篇",
           "作文每两周一篇，先练结构再练素材"],
    "数": ["课本例题与课后基础题，每天 30 分钟限时做", "错题按「审题/公式/运算/书写」四类归因",
           "每周一次 40 分钟小卷，盯正确率而不是题量"],
    "英": ["单词与短语每天 15 分钟滚动复习", "阅读每天 1 篇 + 完形隔天 1 篇，限时完成",
           "听力隔天一次，做完对音频复述"],
}


def _stage_of(grade):
    return next((g for g in _STAGE_NODES if grade.startswith(g)), "")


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
    key = {s[0]: s for s in subjects}  # 数/语/英
    lines = ["## %s这个学期的节点" % grade, "", node]
    lines.append("本阶段两个可验收目标：%s、%s。" % (goal_a, goal_b))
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
        ("睡前", "当天错题抄进错题本，写一句错因", "15 分钟", "第二天先看做不出"},)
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
    return "
".join(lines)
