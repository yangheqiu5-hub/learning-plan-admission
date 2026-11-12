# -*- coding: utf-8 -*-
"""检索与依据链：RAG 桥接调用、离线模拟语料、时效闸门、免责分级。

这一层对上层暴露：
    rag_search(question, cfg, rid) -> (evidence, source, coverage)
    put_evidence(qid, evidence, src, coverage) / cached_evidence(qid)
    validity_gate(question, evidence) -> gate
    disclaimer_for(question, agent) -> "POLICY" | "MEDICAL" | "GENERAL"
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from functools import wraps

import qclog

LOG = qclog.get("app")

# 同一问的多轮追问共用 qid（前端把 qid 挂在消息对象上）：检索只跑一次，
# 后续轮次直接复用，保证两轮追问看到的是同一份资料。只存内存，
# 不进会话上下文、不进槽位、不写档案；服务重启或多实例丢失时回退重跑。
_EVIDENCE_CACHE = OrderedDict()
_EVIDENCE_LOCK = threading.Lock()
_EVIDENCE_CACHE_MAX = 200


def put_evidence(qid, evidence, src, coverage=None):
    """检索完成后按 qid 存一份，供后续追问轮次复用。"""
    if not qid:
        return
    with _EVIDENCE_LOCK:
        _EVIDENCE_CACHE[str(qid)] = (list(evidence or []), src, dict(coverage or {}))
        while len(_EVIDENCE_CACHE) > _EVIDENCE_CACHE_MAX:
            _EVIDENCE_CACHE.popitem(last=False)


def cached_evidence(qid):
    """取同一问上一轮的检索结果；没取到返回 (None, None, None)，由调用方重跑检索。"""
    if not qid:
        return None, None, None
    with _EVIDENCE_LOCK:
        hit = _EVIDENCE_CACHE.get(str(qid))
    if not hit:
        return None, None, None
    return list(hit[0]), hit[1], dict(hit[2])

def fill_tpl(obj, q):
    if isinstance(obj, str):
        return obj.replace("{query}", q)
    if isinstance(obj, list):
        return [fill_tpl(x, q) for x in obj]
    if isinstance(obj, dict):
        return {k: fill_tpl(v, q) for k, v in obj.items()}
    return obj


def get_path(obj, path):
    if not path:
        return None
    cur = obj
    for p in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(p)
        elif isinstance(cur, list) and p.isdigit():
            idx = int(p)
            cur = cur[idx] if idx < len(cur) else None
        else:
            return None
    return cur


def first_list(obj, depth=0):
    if depth > 4:
        return None
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for v in obj.values():
            found = first_list(v, depth + 1)
            if found is not None:
                return found
    return None


def normalize_items(items, field_map):
    out = []
    for i, it in enumerate(items[:8]):
        if isinstance(it, dict):
            def g(k):
                v = it.get(field_map.get(k) or k)
                return v

            content = g("content") or g("text") or g("chunk") or ""
            try:
                score = float(g("score"))
            except (TypeError, ValueError):
                score = None
            out.append({
                "id": i + 1,
                "title": str(g("title") or g("name") or "片段 %d" % (i + 1)),
                "content": str(content)[:800],
                "source": str(g("source") or g("url") or g("file") or ""),
                "year": str(g("year") or "")[:4],
                "publish_date": str(g("publish_date") or g("date") or ""),
                "org": str(g("org") or g("publisher") or ""),
                "doc_no": str(g("doc_no") or g("code") or ""),
                "score": score,
                "subject_match": it.get("subject_match") if isinstance(it.get("subject_match"), bool) else None,
            })
        else:
            out.append({"id": i + 1, "title": "片段 %d" % (i + 1), "content": str(it)[:900], "source": "", "year": "", "publish_date": "", "org": "", "doc_no": "", "score": None, "subject_match": None})
    return out


def filter_by_coverage(items, coverage):
    """按桥接返回的覆盖判定清理证据，返回 (保留, 剔除数)。

    判定语义（见 rag/kotaemon .../coverage.py）：
      none    —— 没有任何一条证据同时覆盖问题主体 → 全部剔除，按无资料作答；
      partial —— 只有部分证据覆盖主体，其余是相邻主题 → 只保留主体命中的；
      full    —— 已有证据覆盖全部要素 → 保留 top-k（逐条主体头匹配会误杀长句）；
      skipped —— 判定不可用（语料无主体槽位/桥接旧版本）→ 原样保留，不猜。
    主体未命中一律算跑题，避免「拿教育金规划回答围棋段位」。
    """
    status = (coverage or {}).get("status")
    if status not in ("full", "partial", "none"):
        return items, 0
    if status == "none":
        return [], len(items)
    if status == "full":
        # 判定为 full 说明要素已被覆盖；主体头匹配对长句容易误杀（如「北京中考…」），
        # 这时不做逐条剔除，保留 top-k。
        return items, 0
    kept = [it for it in items if it.get("subject_match") is not False]
    for i, it in enumerate(kept, start=1):
        it["id"] = i
    return kept, len(items) - len(kept)


def mock_evidence(question):
    if any(w in question for w in ["入学", "升学", "派位", "政策", "学区", "划片", "小升初", "摇号", "招生"]):
        return [
            {
                "id": 1,
                "title": "北京市义务教育阶段入学工作意见（2026）",
                "content": "2026 年北京市义务教育阶段入学继续实行免试就近入学。小学入学按登记入学为主、单校划片与多校划片相结合；初中入学采取登记入学、对口直升、派位入学等方式。非本市户籍适龄儿童少年入学，其父母或其他法定监护人须持在京务工就业材料、在京实际住所居住材料、全家户口簿、北京市居住证，到居住地所在街道办事处或乡镇人民政府参加入学资格审核，通过后进入入学程序。信息采集时间为当年 5 月 6 日至 5 月 31 日。",
                "source": "mock://jw.beijing.gov.cn",
                "year": "2026",
                "publish_date": "2026-04-18",
                "org": "北京市教育委员会",
                "doc_no": "京教基二〔2026〕3 号",
            },
            {
                "id": 2,
                "title": "海淀区 2026 年初中入学工作实施细则",
                "content": "海淀区 2026 年初中入学坚持免试就近原则。登记入学与派位入学相结合：符合条件的小学毕业生可填报登记入学意向，报名人数超过招生计划的，以派位方式录取。具有海淀区学籍的小学毕业生，按学籍所在片区参加派位；跨区回海淀升学的，需在规定时间内办理回区手续。公办寄宿学校招生计划较上年压减，民办学校与公办学校同步招生、同步录取。",
                "source": "mock://hd.bjedu.cn",
                "year": "2026",
                "publish_date": "2026-05-09",
                "org": "海淀区教育委员会",
                "doc_no": "海教发〔2026〕11 号",
            },
            {
                "id": 3,
                "title": "义务教育入学常见问题（2025 年版）",
                "content": "关于非本市户籍儿童入学：需提供的材料包括务工就业材料、实际住所居住材料、全家户口簿、北京市居住证。各区对社保缴纳年限、居住年限的要求不完全一致，以各区细则为准。回户籍地入学需在户籍所在区县办理，具体流程咨询当地教育行政部门。",
                "source": "mock://jw.beijing.gov.cn/faq",
                "year": "2025",
                "publish_date": "2025-04-20",
                "org": "北京市教育委员会",
                "doc_no": "",
            },
        ]
    if any(w in question for w in ["特长", "竞赛", "白名单", "编程", "信息学", "机器人", "科技"]):
        return [
            {
                "id": 1,
                "title": "2026 年面向中小学生的全国性竞赛活动名单（白名单）解读",
                "content": "白名单赛事每年由教育部公布，2026 年名单共 39 项。与科技特长相关的包括全国青少年科技创新大赛、全国中小学信息技术创新与实践大赛、世界机器人大赛青少年组等。白名单赛事结果不作为中小学招生入学依据，但可作为学生综合素质评价的材料。参赛应以兴趣与能力发展为目的，不宜以升学加分为唯一目标。",
                "source": "mock://moe.gov.cn",
                "year": "2026",
                "publish_date": "2026-02-26",
                "org": "教育部",
                "doc_no": "",
            },
            {
                "id": 2,
                "title": "科技特长生的培养节奏：从兴趣到竞赛的三年路径",
                "content": "小学阶段以兴趣启蒙与基础工具为主，建议每周固定 2—3 小时的项目式练习；进入初中后可按「一项主攻 + 一项辅助」收敛，主攻方向应能持续产出作品或参赛记录。信息学方向需注意：入门以逻辑与算法思维为主，不建议过早追求难度；一般建议在掌握一门语言基础后，再进入算法训练。",
                "source": "mock://internal/curriculum",
                "year": "",
                "publish_date": "2026-06-11",
                "org": "启程教研",
                "doc_no": "",
            },
        ]
    if any(w in question for w in ["留学", "出国", "国际", "雅思", "托福"]):
        return [
            {
                "id": 1,
                "title": "主流留学目的地本科申请要素对比",
                "content": "美国本科申请为综合评估，核心要素包括高中成绩单（GPA）、语言成绩、标化考试（部分学校可选）、课外活动与文书。英国本科通过 UCAS 申请，更看重学术成绩与专业相关度，通常需要预科或 A-Level/IB 成绩。加拿大与澳大利亚对高考成绩的接受度较高，部分院校可用高考成绩直接申请。各国签证与资金证明要求不同，需提前 12—18 个月规划。",
                "source": "mock://internal/abroad",
                "year": "2026",
                "publish_date": "2026-03-02",
                "org": "启程教研",
                "doc_no": "",
            }
        ]
    return [
        {
            "id": 1,
            "title": "小学中年级注意力发展的年龄特点",
            "content": "8—10 岁儿童的持续注意力时长通常在 20—25 分钟左右，超过这个时长出现走神属于正常生理现象，不等于注意力缺陷。判断是否需要专业评估，关键看两点：是否只在特定场景（如写作业）出现，而在感兴趣的活动（如搭积木、看课外书）中能持续投入；以及是否持续半年以上并影响学业与社交。",
            "source": "mock://internal/dev-psych",
            "year": "2025",
            "publish_date": "2025-09-15",
            "org": "启程教研",
            "doc_no": "",
        },
        {
            "id": 2,
            "title": "作业拖拉的常见成因与分段干预",
            "content": "作业拖拉通常不是态度问题，常见成因包括：任务启动困难（不知道从哪开始）、任务颗粒度过大（一项作业看起来像一座山）、时间感缺失（对 30 分钟有多长没有概念）、以及完成后被追加任务（做得快反而被加练）。干预上优先做任务切分与启动动作设计，其次才是时间管理工具。",
            "source": "mock://internal/learning",
            "year": "",
            "publish_date": "2026-01-08",
            "org": "启程教研",
            "doc_no": "",
        },
        {
            "id": 3,
            "title": "错题归类的四象限方法",
            "content": "把错题按「会不会」和「细不细」两个维度分成四类：会而错（熟练度与检查习惯问题）、不会但看得懂（理解不牢）、完全不会（知识缺口）、看不懂题（阅读与审题问题）。四类对应完全不同的干预动作，混在一起刷题效率最低。建议每周固定一次 20 分钟的归类，只归类不讲题。",
            "source": "mock://internal/method",
            "year": "",
            "publish_date": "2025-11-20",
            "org": "启程教研",
            "doc_no": "",
        },
    ]


def thread_bound(rid, fn):
    """把问句 ID 带进线程池跑的活里。

    日志按线程记归属，线程池里换了线程，不主动绑一下就会落进 _server.log。
    """
    def run(*args, **kw):
        qclog.bind(rid)
        try:
            return fn(*args, **kw)
        finally:
            qclog.unbind()
    return run


def rag_search(question, cfg, rid=None):
    # 检索跑在线程池里，线程换了但 rid 是同一个：绑一下，日志才会落进同一问的文件
    if rid:
        qclog.bind(rid)
    rag = cfg.get("rag", {})
    if not rag.get("enabled") or not rag.get("url"):
        return mock_evidence(question), "mock", {"status": "skipped"}
    try:
        body = json.dumps(fill_tpl(rag.get("request_template") or {"query": "{query}"}, question), ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        headers.update(rag.get("headers") or {})
        req = urllib.request.Request(rag["url"], data=body, headers=headers, method=rag.get("method", "POST"))
        with urllib.request.urlopen(req, timeout=rag.get("timeout", 30)) as resp:
            raw = json.loads(resp.read().decode("utf-8", "ignore"))
        arr = get_path(raw, rag.get("response_path")) if rag.get("response_path") else None
        if not isinstance(arr, list):
            arr = first_list(raw) or []
        coverage = raw.get("coverage") if isinstance(raw, dict) else None
        if not isinstance(coverage, dict):
            coverage = {"status": "skipped"}
        items = normalize_items(arr, rag.get("field_map") or {})
        kept, dropped = filter_by_coverage(items, coverage)
        if dropped:
            LOG.info("[%s] [rag] 覆盖判定=%s，剔除 %d 段未覆盖问题主体的证据（主体=%s，缺失=%s）",
                     rid or "-", coverage.get("status"), dropped,
                     coverage.get("subjects") or "-",
                     [m.get("value") for m in (coverage.get("missing") or [])] or "-")
        if items and not kept:
            # 判定为 partial 但没有任何证据覆盖主体：对生成侧等价于「无资料」，
            # 否则提示词会按「只覆盖相邻主题」写，实际却没有任何可用片段。
            coverage = dict(coverage)
            coverage["status"] = "none"
            LOG.warning("[%s] [rag] 检索到的 %d 段都与问题无关，按「无资料」作答", rid or "-", len(items))
        return kept, "rag", coverage
    except Exception as exc:
        LOG.warning("[%s] [rag] 调用失败：%s: %s | 已降级为内置示例资料", rid or "-", type(exc).__name__, exc)
        return mock_evidence(question), "mock-fallback", {"status": "skipped"}


POLICY_WORDS = ["入学", "升学", "政策", "派位", "学区", "划片", "招生", "报名", "录取", "摇号", "中考", "小升初", "选科", "志愿"]


def validity_gate(question, evidence):
    target = None
    m = re.search(r"(20\d{2})\s*年", question)
    if m:
        target = int(m.group(1))
    years = []
    for e in evidence:
        y = e.get("year") or ""
        y = re.sub(r"\D", "", str(y))[:4]
        if not y:
            mm = re.search(r"(20\d{2})\s*年", e.get("content", ""))
            y = mm.group(1) if mm else ""
        if y:
            years.append(int(y))
    is_policy = any(w in question for w in POLICY_WORDS)
    if not is_policy:
        return {"status": "skip", "target": target, "years": sorted(set(years)), "is_policy": False}
    if not target:
        return {"status": "no-target", "target": None, "years": sorted(set(years)), "is_policy": True}
    if not years:
        return {"status": "unknown", "target": target, "years": [], "is_policy": True}
    newest = max(years)
    if target in years:
        return {"status": "pass", "target": target, "years": sorted(set(years)), "is_policy": True}
    if target > newest:
        return {"status": "blocked", "target": target, "newest": newest, "years": sorted(set(years)), "is_policy": True}
    return {"status": "partial", "target": target, "newest": newest, "years": sorted(set(years)), "is_policy": True}


GATE_TEXT = {
    "blocked": "{target} 年的政策目前还没有发布，最新可查的是 {newest} 年。下面先按 {newest} 年的口径讲清楚，等正式文件出来再对一遍差异。",
    "unknown": "检索到的资料没有标注发布年份，无法做时效校验，下面的内容请以官方文件为准。",
    "partial": "目标年份是 {target} 年，检索资料最新到 {newest} 年，可能有未覆盖的年度调整。",
}


def disclaimer_for(question, agent):
    if any(w in question for w in ["多动症", "自闭", "抑郁", "焦虑", "诊断", "吃药", "抽动", "智力"]):
        return "MEDICAL"
    if agent["id"] == "admission" or any(w in question for w in POLICY_WORDS):
        return "POLICY"
    return "GENERAL"


DISCLAIMER_TEXT = {
    "MEDICAL": "以上内容不构成任何诊断或医疗建议。是否需要评估必须由医生判断，请前往正规医院儿童心理科或儿童保健科就诊。",
    "POLICY": "政策具有时效性与区域差异，具体以当年当地教育行政部门发布的正式文件为准。",
    "GENERAL": "以上为通用建议，不构成决策依据，请结合孩子实际情况调整。",
}
