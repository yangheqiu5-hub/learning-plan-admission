# -*- coding: utf-8 -*-
"""本地课程地图（ADR-0055 D10）：只读 data/curriculum/*.json。

运行时不为查目录发网络请求：教材版本、章节、知识点先由本地地图给出，
联网只补「这个年级现在怎么安排」和地图没覆盖的细节。每条都带 source，
模型写进答案的章节/篇目必须能在这里或证据里找到，避免凭空编书目。
"""
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CACHE = {}


# 年级 -> 地图文件名（ADR-0058 全学段）。档案与 PlanBrief 传 GRADE_SEQ 汉字形态
# （「三年级」「初一」），但 explicit_grade 抓取与 plan_check 的 _STAGE_NODES 用
# 「3年级/7年级」形态——两套键都收，谁进来都命中；幼儿园没有教材地图（学龄前
# 走 age_action 里程碑路径），不在表内。
_GRADE_FILES = {
    "一年级": "primary1", "二年级": "primary2", "三年级": "primary3",
    "四年级": "primary4", "五年级": "primary5", "六年级": "primary6",
    "1年级": "primary1", "2年级": "primary2", "3年级": "primary3",
    "4年级": "primary4", "5年级": "primary5", "6年级": "primary6",
    "初一": "junior1", "初二": "junior2", "初三": "junior3",
    "七年级": "junior1", "八年级": "junior2", "九年级": "junior3",
    "7年级": "junior1", "8年级": "junior2", "9年级": "junior3",
    "高一": "high1", "高二": "high2", "高三": "high3",
}


def _file_key(grade):
    return _GRADE_FILES.get(str(grade or "").strip(), "")


def _path(grade):
    name = _file_key(grade)
    return os.path.join(_ROOT, "data", "curriculum", name + ".json") if name else ""


def load(grade):
    """读取某年级的地图；没有地图返回空结构（调用方走 evidence_gap）。"""
    p = _path(grade)
    if not p or not os.path.isfile(p):
        return {"grade": grade, "subjects": {}}
    if p not in _CACHE:
        with open(p, "r", encoding="utf-8") as f:
            _CACHE[p] = json.load(f)
    return _CACHE[p]


def has_map(grade):
    return bool(_path(grade) and os.path.isfile(_path(grade)))


def _norm_subject(s):
    s = str(s or "").strip()
    return "英语" if s == "外语" else s


# 主题词与教材目录用词不总是一致：「文言文」在目录里落成「虚词/文言翻译」，
# 「古诗文」落成「古诗词诵读」。这里只做检索同义词，不改教材事实。
_TOPIC_ALIASES = {
    "文言文": ("虚词", "文言翻译", "词类活用", "特殊句式", "古今异义"),
    "古诗文": ("古诗词诵读", "名句默写", "意象"),
    "现代文阅读": ("现当代", "小说", "散文", "信息类文本"),
    "作文": ("写作", "议论文", "审题立意"),
    "听力": ("听力", "听说"),
    "阅读": ("阅读", "七选五", "完形"),
    "语法": ("语法", "时态", "从句"),
    "写作": ("写作", "读后续写", "应用文"),
}


def _score(topic, chapter, points):
    if not topic:
        return 0
    hay = str(chapter or "") + " " + " ".join(str(x) for x in (points or []))
    terms = [topic] + list(_TOPIC_ALIASES.get(topic) or ())
    if topic == str(chapter or ""):
        return 100
    if any(t in hay for t in terms):
        return 50
    # 两字以上主题词做包含匹配；单字（如「文」）不参与，避免误命中
    for t in terms:
        if len(t) >= 2:
            for part in t.replace("和", " ").replace("与", " ").split():
                if len(part) >= 2 and part in hay:
                    return 30
    return 0


def lookup(grade, subject="", topic="", edition="", limit=6):
    """按年级/学科/主题取课程条目，按相关度排序；topic 为空时返回该学科前几章。

    返回项含 id（[C1] 形式由调用方或 prompt_block 编）、subject/book/chapter/
    knowledge_points/source/edition/score。没有地图或没有学科时返回空列表。
    """
    data = load(grade)
    subjects = data.get("subjects") or {}
    subject = _norm_subject(subject)
    if subject and subject not in subjects:
        return []
    out = []
    for subj, pack in subjects.items():
        if subject and subj != subject:
            continue
        ed = pack.get("edition") or ""
        for book in pack.get("books") or []:
            for ch in book.get("chapters") or []:
                points = ch.get("knowledge_points") or []
                score = _score(topic, ch.get("chapter"), points)
                if topic and score <= 0:
                    continue
                out.append({
                    "subject": subj,
                    "edition": ed,
                    "book": book.get("book") or "",
                    "chapter": ch.get("chapter") or "",
                    "knowledge_points": points,
                    "source": book.get("source") or pack.get("source") or "",
                    "optional": bool(book.get("optional")),
                    "term": book.get("term") or "",
                    "score": score,
                })
    # 同分/无主题时保持教材目录顺序（JSON 里的章序），不再按章节名字典序
    # 把「古诗词诵读」排到「第一单元」前面。
    out.sort(key=lambda x: (-x["score"], 0 if not x.get("optional") else 1,
                            x["subject"], x["book"]))
    return out[:max(1, int(limit or 6))]


# 能力项（听说读写类）：教材里不落某一章正文，目录别名匹配不到；
# 没有这一层，「听力怎么练」会拿到空地图，答案退回通用练法。
# ADR-0058 起按年级派生文件（ability_high2.json、ability_junior1.json…），
# 小学不做 ability（无板块化题型概念，章节锚点够用），没有文件即返回空。
_ABILITY_CACHE = {}


def _ability_path(grade):
    name = _file_key(grade)
    return os.path.join(_ROOT, "data", "curriculum", "ability_" + name + ".json") if name else ""


def _ability(grade):
    if grade not in _ABILITY_CACHE:
        _ABILITY_CACHE[grade] = {}
        p = _ability_path(grade)
        if p and os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                # 双形态年级（「三年级」/「3年级」）映射到同一地图名，按文件名等价校验，
                # 否则「3年级」进「来会因文件里写「三年级」而被当成无地图。
                if _file_key(str(d.get("grade") or "")) == _file_key(str(grade)):
                    _ABILITY_CACHE[grade] = d.get("items") or {}
            except (OSError, ValueError):
                _ABILITY_CACHE[grade] = {}
    return _ABILITY_CACHE[grade]


def ability(grade, topic):
    """能力项落点；没有该能力项或没有该年级地图时返回空 dict。"""
    if not topic or not has_map(grade):
        return {}
    it = _ability(grade).get(str(topic))
    if not it:
        return {}
    out = dict(it)
    out["score"] = 60
    out["optional"] = False
    out["term"] = ""
    out["kind"] = "ability"
    return out


def for_brief(brief, limit=8):
    """按 PlanBrief 取课程条目：有问题主题取主题相关章节；规划类取语数英各一段。"""
    brief = brief or {}
    grade = brief.get("grade") or ""
    if not has_map(grade):
        return []
    subject = brief.get("subject") or ""
    topic = brief.get("topic") or ""
    edition = brief.get("textbook", {}).get("edition") or ""
    if topic:
        rows = lookup(grade, subject, topic, edition, limit=limit)
        ab = ability(grade, topic)
        # 能力项和目录章节都给：听力/作文先落能力板块，再补相关单元。
        return ([ab] + rows)[:limit] if ab else rows
    if subject:
        return lookup(grade, subject, "", edition, limit=min(2, limit))
    # 规划类没有具体学科：每个学科取第一章，保证语数英都有教材锚点，
    # 不能按全表排序截断（那会把语文挤出去）。
    out = []
    for subj in (brief.get("subjects") or ["数学", "语文", "英语"]):
        out.extend(lookup(grade, subj, "", edition, limit=1))
    return out[:limit]


def prompt_block(entries, limit=8):
    """把课程条目排成 [C1] 块，供 detail_plan 提示词引用。"""
    rows = list(entries or [])[:limit]
    if not rows:
        return "（本地课程地图暂无该年级/学科的条目，具体章节请以学校本学期课本为准）"
    lines = []
    for i, r in enumerate(rows, 1):
        pts = "、".join(str(x) for x in (r.get("knowledge_points") or [])[:8])
        lines.append("[C%d] %s｜%s｜%s｜%s｜知识点：%s｜来源：%s" % (
            i, r.get("subject") or "", r.get("edition") or "", r.get("book") or "",
            r.get("chapter") or "", pts or "—", r.get("source") or "—"))
    return "\n".join(lines)


def ids(entries):
    return ["C%d" % i for i, _ in enumerate(entries or [], 1)]


def coverage(entries):
    return {"count": len(entries or []), "subjects": sorted({r.get("subject") for r in (entries or []) if r.get("subject")})}
