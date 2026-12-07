# -*- coding: utf-8 -*-
"""分级检索查询（ADR-0055 D11）。

每条查询只服务一个意图，不再把「年级 + 学科 + 学习规划」一条查到底：
规划类先查这个年级的假期怎么排，再查语数英教材章节；问题类先查知识点，
再查教材位置，最后查一个例题/解法。结果按 kind 写进证据，答案骨架和
验收都能按 kind 分工。
"""
from core import curriculum


def _q(*parts):
    return " ".join(str(x).strip() for x in parts if str(x or "").strip())


def _entry_for(entries, subject):
    for e in entries or []:
        if e.get("subject") == subject:
            return e
    return {}


def build_plan_queries(brief, entries=None):
    """返回 [{query, kind, label, why}]；最多 5 条，按优先级排序。"""
    b = brief or {}
    entries = entries if entries is not None else (b.get("curriculum") or [])
    g = b.get("grade") or b.get("span") or ""
    subj = b.get("subject") or ""
    topic = b.get("topic") or ""
    scene = b.get("scene") or ""
    kind = b.get("kind") or "plan"
    tb = b.get("textbook") or {}
    edition = tb.get("edition") or ""
    book = tb.get("book") or ""
    chapter = tb.get("chapter") or ""
    # 查询词只带最关键的 2 个知识点，整串 8 个会把搜索引擎带偏。
    points = "、".join((b.get("knowledge_points") or [])[:2])
    out = []

    def add(kind_, query, label, why):
        q = _q(query)
        if q and not any(x["query"] == q for x in out):
            out.append({"query": q, "kind": kind_, "label": label, "why": why})

    if kind == "plan":
        add("plan", _q(g, scene, "学习规划", "每天 具体安排"), "安排",
            "这个年级的假期/阶段怎么排、每天多少量")
        for s in (b.get("subjects") or ["数学", "语文", "英语"]):
            e = _entry_for(entries, s)
            if not e:
                continue
            add("textbook", _q(e.get("edition") or edition, g, s,
                                e.get("book") or "", e.get("chapter") or "",
                                "目录 知识点"), "教材", "%s的教材位置与章节" % s)
        if topic:
            add("knowledge", _q(g, subj, topic, "知识点 题型 解题方法"), "知识点",
                "具体主题的知识点与题型")
    else:
        if b.get("bridge"):
            # 衔接类：先问「高中哪些内容吃初中底子」，再问一个可照写的衔接路径；
            # 不先查「知识点题型」——那会把答案带回高二第一章，而不是欠账本身。
            add("bridge", _q(g, subj, "哪些内容 需要 初中 基础 衔接"), "衔接",
                "高中内容里哪些点靠初中底子")
            add("plan", _q(g, subj, "基础不牢 怎么补 顺序"), "补法",
                "先补哪几块、按什么顺序补")
            add("knowledge", _q(subj, "初中", "核心 知识点 汇总"), "初中底子",
                "孩子缺的具体初中知识点")
            add("solution", _q(g, subj, "例题 解析 步骤"), "解法",
                "一个可照着讲的例题与解法")
            return out[:5]
        add("knowledge", _q(g, subj, topic, points, "知识点 题型 解题方法"), "知识点",
            "先定位要补的知识点")
        if chapter or book:
            if (entries and entries[0].get("kind") == "ability") or "板块" in str(chapter):
                add("textbook", _q(g, subj, chapter, topic, "教材 板块 训练方法"),
                    "教材", "这类能力项在教材哪个板块、怎么练")
            else:
                add("textbook", _q(edition, g, subj, book, chapter, topic, "教材 目录 知识点"),
                    "教材", "这些知识点在教材的哪一章")
        add("solution", _q(g, subj, topic or "薄弱点", "例题 解析 步骤"), "解法",
            "一个可照着讲的例题与解法")
    return out[:5]


def labels(rows):
    return {r.get("kind"): r.get("label") for r in rows or []}


def kinds(rows):
    return [r.get("kind") for r in rows or []]


def coverage(rows):
    return {"count": len(rows or []), "kinds": sorted({r.get("kind") for r in (rows or []) if r.get("kind")})}
