# -*- coding: utf-8 -*-
"""PlanBrief（ADR-0055 D9）：把家长原话拆成可检索、可验收的规划任务。

没有这一步，详细规划只能拿到「高二 + 数学」这种粒度，检索停在
「高二数学学习规划」，答案自然退回通用范式。这里先确定性抽年级/学科/
主题/知识点/题型/场景/教材版本，抽不到的主题留空，由检索层用教材章节补，
不把「猜」写进答案。
"""
import re

from core.child import norm_grade, plan_target
from core import curriculum

_SCENES = ("寒假", "暑假", "周末", "期中", "期末", "开学", "国庆", "五一")

# 纯粹问年龄/启蒙/入园的问题不是「高二规划」：「三到六岁的孩子怎么启蒙」原样
# 掉进档案高二，答案通篇高二（2026-12-07 golden 实测）。这类问题没有可检索的
# 学段课程地图，主题是启蒙/习惯，不是某个年级的学科内容。
_AGE_Q = re.compile(
    r"(?:[0-9一二三四五六七八九十两]+\s*(?:到|至|~|～|-)\s*[0-9一二三四五六七八九十两]+\s*(?:岁|个月))"
    r"|(?:[0-9一二三四五六七八九十两]+\s*(?:岁|个月)的?孩子)"
    r"|(?:(?:幼儿园|托班|早教|入园|幼小衔接))")
_AGE_THEMES = ("启蒙", "习惯", "识字", "阅读", "专注力", "语言", "运动", "自理", "作息", "幼小衔接")


def detect_age_question(question):
    """问的是学龄前孩子（年龄/幼儿园/启蒙）返回原文片段，否则空。

    这类问题按档案年级作答就是答非所问：家长问的是三岁和六岁的启蒙，
    答案不该出现「高二第一章」。
    """
    m = _AGE_Q.search(question or "")
    return m.group(0) if m else ""

_SUBJECT_WORDS = (
    ("数学", ("数学", "函数", "导数", "三角", "数列", "几何", "圆锥", "椭圆",
             "双曲线", "抛物线", "概率", "统计", "向量", "不等式", "复数",
             "集合", "排列组合", "微积分")),
    ("语文", ("语文", "文言文", "古诗文", "古诗词", "作文", "写作", "阅读",
             "现代文", "默写", "病句", "成语", "字音字形", "名著")),
    ("英语", ("英语", "外语", "听力", "完形", "语法", "单词", "词汇", "听说")),
    ("物理", ("物理", "力学", "电磁学", "牛顿", "电路", "运动学")),
    ("化学", ("化学", "有机", "无机", "电化学", "反应原理")),
    ("生物", ("生物", "遗传", "细胞", "生态")),
    ("历史", ("历史",)),
    ("地理", ("地理",)),
    ("政治", ("政治", "道法", "道德与法治")),
)

# 主题词表：长词优先，避免「函数」把「导数」抢走。knowledge_points 是本主题
# 在课程地图/检索里的抓手，不是要模型全部罗列；prompt 会要求只写资料支持的。
_TOPICS = (
    {"subject": "数学", "topic": "导数", "keywords": ("导数", "微积分", "切线", "单调性", "极值", "最值", "含参讨论"),
     "knowledge_points": ["导数的概念及其几何意义", "基本初等函数的导数", "导数的四则运算法则", "复合函数求导", "利用导数研究单调性", "极值与最值", "含参讨论", "零点问题"],
     "problem_type": "导数与函数单调性/极值综合"},
    {"subject": "数学", "topic": "圆锥曲线", "keywords": ("圆锥曲线", "椭圆", "双曲线", "抛物线", "离心率", "弦长", "中点弦"),
     "knowledge_points": ["椭圆及其标准方程", "椭圆的几何性质", "双曲线及其标准方程", "双曲线的渐近线", "抛物线及其标准方程", "直线与圆锥曲线的位置关系", "弦长与中点弦"],
     "problem_type": "圆锥曲线综合"},
    {"subject": "数学", "topic": "数列", "keywords": ("数列", "等差", "等比", "通项", "前n项和"),
     "knowledge_points": ["数列的概念", "等差数列", "等差数列的前n项和", "等比数列", "等比数列的前n项和", "数学归纳法"],
     "problem_type": "数列通项与求和"},
    {"subject": "数学", "topic": "立体几何", "keywords": ("立体几何", "空间向量", "空间角", "二面角", "线面角"),
     "knowledge_points": ["空间向量及其运算", "空间向量基本定理", "空间直角坐标系", "用空间向量研究位置关系", "用空间向量求距离与夹角"],
     "problem_type": "空间向量与立体几何"},
    {"subject": "数学", "topic": "概率统计", "keywords": ("概率", "统计", "排列组合", "二项式", "随机变量", "正态分布", "回归", "独立性检验"),
     "knowledge_points": ["计数原理", "排列与组合", "二项式定理", "条件概率", "离散型随机变量", "二项分布与超几何分布", "正态分布", "线性回归与独立性检验"],
     "problem_type": "概率统计"},
    {"subject": "数学", "topic": "函数", "keywords": ("函数", "定义域", "值域", "指数", "对数", "零点"),
     "knowledge_points": ["函数的概念与表示", "定义域与值域", "单调性与奇偶性", "指数函数", "对数函数", "函数与方程", "零点"],
     "problem_type": "函数性质与零点"},
    {"subject": "语文", "topic": "文言文", "keywords": ("文言文", "虚词", "实词", "之乎者也", "翻译", "断句", "词类活用", "特殊句式"),
     "knowledge_points": ["之、其、而、以、于等虚词", "重要实词与古今异义", "词类活用", "判断句/被动句/倒装句", "文言翻译", "断句"],
     "problem_type": "文言文阅读与翻译"},
    {"subject": "语文", "topic": "作文", "keywords": ("作文", "议论文", "写作", "审题", "立意", "素材"),
     "knowledge_points": ["审题立意", "议论文结构", "论据与素材", "论证方法", "语言表达"],
     "problem_type": "议论文写作"},
    {"subject": "语文", "topic": "古诗文", "keywords": ("古诗", "诗歌", "默写", "鉴赏", "意象"),
     "knowledge_points": ["常见意象", "表达技巧", "思想感情", "名句默写", "对比阅读"],
     "problem_type": "古代诗歌鉴赏与默写"},
    {"subject": "语文", "topic": "现代文阅读", "keywords": ("现代文", "阅读理解", "小说", "散文", "信息类文本"),
     "knowledge_points": ["信息筛选与整合", "论证分析", "小说人物/情节/环境", "散文情感与手法", "答题规范"],
     "problem_type": "现代文阅读"},
    {"subject": "英语", "topic": "听力", "keywords": ("听力", "听说"),
     "knowledge_points": ["短对话", "长对话", "独白", "数字与时间", "场景词", "同义替换"],
     "problem_type": "英语听力"},
    {"subject": "英语", "topic": "阅读", "keywords": ("阅读", "七选五", "完形", "词汇"),
     "knowledge_points": ["主旨大意", "细节理解", "推理判断", "词义猜测", "七选五", "完形填空"],
     "problem_type": "英语阅读"},
    {"subject": "英语", "topic": "语法", "keywords": ("语法", "时态", "从句", "非谓语", "被动"),
     "knowledge_points": ["时态与语态", "定语从句", "名词性从句", "状语从句", "非谓语动词"],
     "problem_type": "英语语法"},
    {"subject": "英语", "topic": "写作", "keywords": ("英语写作", "应用文", "读后续写"),
     "knowledge_points": ["应用文格式", "要点覆盖", "衔接词", "读后续写情节", "语言升级"],
     "problem_type": "英语写作"},
    {"subject": "", "topic": "初中衔接", "keywords": ("初中没打好", "初中基础", "衔接", "没学好", "欠账"),
     "knowledge_points": ["初中核心概念", "初高中衔接点", "先补哪一块", "用高中题反查漏洞"],
     "problem_type": "初高中衔接"},
)

_PROBLEM_WORDS = ("怎么学", "怎么补", "怎么练", "怎么提", "不会", "薄弱", "丢分", "错题",
                  "例题", "解题", "没打好", "没学好", "欠账", "衔接", "听不懂", "看不懂")

# 「高三数学怎么冲刺」「高二期末复习怎么排」问的是阶段规划，但带了学科，不能被
# 当成具体问题走问题链骨架（那会逼模型编一道例题）；这些词只说明场景，不说明题型。
_PLAN_SCENE_WORDS = ("冲刺", "复习", "备考", "提分", "逆袭", "查漏", "期末", "期中", "月考")


def _clean(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _detect_subject(q):
    hits = []
    for subj, words in _SUBJECT_WORDS:
        if any(w in q for w in words):
            hits.append(subj)
    # 去重保序；「外语」归英语
    out = []
    for s in hits:
        s = "英语" if s == "外语" else s
        if s not in out:
            out.append(s)
    return out


def _detect_topic(q):
    for t in _TOPICS:
        if any(k in q for k in t["keywords"]):
            return dict(t)
    return {}


def _detect_scene(q):
    return next((s for s in _SCENES if s in q), "")


def _textbook_edition(child, subject):
    raw = (child or {}).get("textbook_edition") or (child or {}).get("textbook_version") or ""
    if isinstance(raw, dict):
        return str(raw.get(subject) or raw.get("default") or "").strip()
    return str(raw or "").strip()


def build_brief(question, child=None, target=None):
    """返回可 JSON 序列化的 PlanBrief；不调用模型，不联网。"""
    q = _clean(question)
    child = child or {}
    age_slot = detect_age_question(q)
    target = target or plan_target(q, child) or {}
    grades = [norm_grade(g) for g in (target.get("grades") or []) if str(g).strip()]
    span = str(target.get("span") or "").strip()
    grade = grades[0] if grades else ""
    if age_slot and str(target.get("src") or "") == "profile":
        # 只提到年龄、问题是学龄前启蒙：不许拿档案年级顶替。
        grades, span, grade = [], "", ""
    subs = _detect_subject(q)
    topic_info = _detect_topic(q)
    topic = str(topic_info.get("topic") or "")
    if topic_info.get("subject"):
        if topic_info["subject"] not in subs:
            subs = [topic_info["subject"]] + subs
    subject = subs[0] if subs else ""
    kind = "problem" if (topic_info or any(w in q for w in _PROBLEM_WORDS)) else "plan"
    if kind == "problem" and not topic_info and any(w in q for w in _PLAN_SCENE_WORDS):
        kind = "plan"
    if kind == "problem" and not topic_info and any(w in q for w in _PLAN_SCENE_WORDS):
        kind = "plan"
    if not q:
        kind = "plan"
    scene = _detect_scene(q)
    bridge = bool(topic == "初中衔接" or "初中" in q and any(w in q for w in ("衔接", "没打好", "没学好", "补")))
    # 规划类没点学科时覆盖语数英；问题类没点学科就留空，提示先确认
    subjects = subs[:] if subs else (["数学", "语文", "英语"] if kind == "plan" else [])
    edition = _textbook_edition(child, subject)
    entries = curriculum.for_brief({
        "grade": grade, "subject": subject, "topic": topic, "subjects": subjects,
        "textbook": {"edition": edition},
    }, limit=8)
    textbook = {}
    if entries:
        e0 = entries[0]
        textbook = {
            "edition": e0.get("edition") or "",
            "book": e0.get("book") or "",
            "chapter": e0.get("chapter") or "",
            "source": e0.get("source") or "",
        }
    # 初中衔接问的是「高中内容里哪些点用到初中底子」，不能把高二第一章当答案；
    # 没有专门的衔接地图时先留空，由 bridge 检索和答案里的「资料缺口」补。
    if bridge:
        entries = []
        textbook = {}
    conf = "low"
    if grade and subject and (topic or entries):
        conf = "high"
    elif grade and subject:
        conf = "medium"
    elif grade:
        conf = "medium"
    return {
        "question": q,
        "grade": grade,
        "grades": grades,
        "span": span,
        "subject": subject,
        "subjects": subjects,
        "topic": topic,
        "knowledge_points": list(topic_info.get("knowledge_points") or []),
        "problem_type": str(topic_info.get("problem_type") or ""),
        "scene": scene,
        "kind": "age" if age_slot and not grade else kind,
        "age_slot": age_slot,
        "bridge": bridge,
        "textbook": textbook,
        "edition_assumed": bool(not edition and textbook),
        "confidence": conf,
        "needs_topic": bool(kind == "problem" and not topic),
        "source": str(target.get("src") or ""),
        "curriculum": entries,
    }


def prompt_block(brief):
    """给 detail_plan 提示词看的紧凑事实块。"""
    b = brief or {}
    tb = b.get("textbook") or {}
    lines = [
        "年级：%s（学段：%s）" % (b.get("grade") or "未识别", b.get("span") or "未识别"),
        "学科：%s" % ("、".join(b.get("subjects") or []) or "未识别"),
        "主题：%s" % (b.get("topic") or "未指定（按年级规划或教材章节展开）"),
        "场景：%s" % (b.get("scene") or "未指定"),
        "任务类型：%s" % ("具体问题解决" if b.get("kind") == "problem" else "阶段规划"),
        "教材：%s %s %s" % (tb.get("edition") or "", tb.get("book") or "", tb.get("chapter") or ""),
        "教材版本假设：%s" % ("是（档案未填，按默认版本）" if b.get("edition_assumed") else "否"),
        "知识点：%s" % ("、".join(b.get("knowledge_points") or []) or "待检索补充"),
        "题型：%s" % (b.get("problem_type") or "未指定"),
        "置信度：%s" % (b.get("confidence") or "low"),
    ]
    return "\n".join(lines)
