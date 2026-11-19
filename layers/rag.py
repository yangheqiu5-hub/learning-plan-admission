# -*- coding: utf-8 -*-
"""检索与依据链：RAG 桥接调用、离线模拟语料、时效闸门、免责分级。

这一层对上层暴露：
    rag_search(question, cfg, rid, hint=None) -> (evidence, source, coverage, pool)
    put_evidence(qid, evidence, src, coverage, pool) / cached_evidence(qid)
    rerank(pool, ranked, final_k, per_doc_cap) -> evidence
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


def put_evidence(qid, evidence, src, coverage=None, pool=None):
    """检索完成后按 qid 存一份，供后续追问轮次复用。

    pool 是未按覆盖过滤的候选池：追问拿到新条件后，用它给新检索结果补位。
    """
    if not qid:
        return
    with _EVIDENCE_LOCK:
        _EVIDENCE_CACHE[str(qid)] = (list(evidence or []), src, dict(coverage or {}),
                                     list(pool or []))
        while len(_EVIDENCE_CACHE) > _EVIDENCE_CACHE_MAX:
            _EVIDENCE_CACHE.popitem(last=False)


def cached_evidence(qid):
    """取同一问上一轮的检索结果；没取到返回 (None, None, None, None)，由调用方重跑检索。"""
    if not qid:
        return None, None, None, None
    with _EVIDENCE_LOCK:
        hit = _EVIDENCE_CACHE.get(str(qid))
    if not hit:
        return None, None, None, None
    return list(hit[0]), hit[1], dict(hit[2]), list(hit[3]) if len(hit) > 3 else []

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


_SENT_ENDS = "。！？；!?;\n"


def clip_sentence(text, limit=1200):
    """按句子边界截断：资源名、机构名常在段尾，硬切会把名字劈成两半。"""
    s = str(text or "")
    if len(s) <= limit:
        return s
    head = s[:limit]
    cut = max(head.rfind(ch) for ch in _SENT_ENDS)
    if cut >= int(limit * 0.6):
        return head[:cut + 1]
    return head


def normalize_items(items, field_map, limit=8):
    out = []
    for i, it in enumerate(items[:limit]):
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
                "content": clip_sentence(content, 1200),
                "source": str(g("source") or g("url") or g("file") or ""),
                "year": str(g("year") or "")[:4],
                "publish_date": str(g("publish_date") or g("date") or ""),
                "org": str(g("org") or g("publisher") or ""),
                "doc_no": str(g("doc_no") or g("code") or ""),
                # 来源可信度（官方规则/官方口径/经验判断，带精度标注），选科 kb 专用
                "credibility": str(g("credibility") or ""),
                # 官方原文链接（按文号配对，最多 3 条），供回复里做可核实溯源
                "links": [x for x in (it.get("links") or [])
                          if isinstance(x, dict) and str(x.get("url") or "").startswith("http")][:3],
                "score": score,
                # 混合检索的融合分与来源（纯 vector 模式为空）：
                # _pick_diverse 靠它区分「检索命中」与「0 分整节文档」
                "rrf_score": (float(g("rrf_score"))
                              if isinstance(g("rrf_score"), (int, float)) else None),
                "retrieval_source": str(g("retrieval_source") or ""),
                "subject_match": it.get("subject_match") if isinstance(it.get("subject_match"), bool) else None,
                # 追问后重排要靠这两个字段去重和限量：同一篇文档的同一段只能出现一次
                "chunk_id": str(it.get(field_map.get("chunk_id") or "chunk_id") or ""),
                "file_name": str(it.get(field_map.get("file_name") or "file_name")
                                 or g("source") or ""),
                "section_title": str(it.get(field_map.get("section_title") or "section_title") or ""),
                "is_section": bool(it.get("is_section")),
            })
        else:
            out.append({"id": i + 1, "title": "片段 %d" % (i + 1), "content": clip_sentence(it, 1200), "source": "", "year": "", "publish_date": "", "org": "", "doc_no": "", "credibility": "", "links": [], "score": None, "rrf_score": None, "retrieval_source": "", "subject_match": None, "chunk_id": "", "file_name": "", "section_title": "", "is_section": False})
    return out


def filter_by_coverage(items, coverage):
    """按桥接返回的覆盖判定清理证据，返回 (保留, 剔除数)。

    判定语义（见 rag/kotaemon .../coverage.py）：
      none    —— 没有任何一条证据同时覆盖问题主体 → 全部剔除，按无资料作答；
      partial —— 只有部分证据覆盖主体，其余是相邻主题 → 只保留主体命中的；
      full    —— 已有证据覆盖全部要素 → 保留 top-k（逐条主体头匹配会误杀长句）；
      skipped —— 判定不可用（语料无主体槽位/桥接旧版本）→ 原样保留，不猜。
    主体未命中一律算跑题，避免「拿教育金规划回答围棋段位」。
    剔除数写回 coverage，供上层记账：被筛掉多少、剩下多少都要能查。
    """
    status = (coverage or {}).get("status")
    if status not in ("full", "partial", "none"):
        return items, 0
    if status == "none":
        if isinstance(coverage, dict):
            coverage["dropped_by_coverage"] = len(items)
        return [], len(items)
    if status == "full":
        # 判定为 full 说明要素已被覆盖；主体头匹配对长句容易误杀（如「北京中考…」），
        # 这时不做逐条剔除，保留 top-k。
        if isinstance(coverage, dict):
            coverage["dropped_by_coverage"] = 0
        return items, 0
    kept = [it for it in items if it.get("subject_match") is not False]
    for i, it in enumerate(kept, start=1):
        it["id"] = i
    if isinstance(coverage, dict):
        coverage["dropped_by_coverage"] = len(items) - len(kept)
    return kept, len(items) - len(kept)


def _pick_diverse(items, final_k=6, per_doc_cap=2):
    """最终进提示词的那几段：每文件最多 per_doc_cap 段。

    不控文件数时 6 段可能全来自两篇，一篇讲偏就等于整份证据讲偏。
    先按每文件 cap 段挑，凑不满再把 cap 放宽到 3，避免文件太少时证据变太少。
    0 分段（整节补全带出来的同节内容）排到有向量分的段后面补位：
    它们的排序位置不代表相关性——实测 0.49 的资源段被 0 分段顶出
    最终名单，而那个 0 分段对本题并没有向量依据。
    """
    items = list(items or [])
    # 排序口径：有融合标记（rrf_score/retrieval_source）或向量分的都算
    # 「检索命中」，保持桥接给的 RRF 顺序；0 分整节文档（无任何检索依据）
    # 后置补位。只被关键词命中的段（retrieval_source=fts, score=-1）不能
    # 和 0 分文档一起丢到最后——那正是 BM25 的价值（分析文档 F5）。
    def _hit(it):
        if it.get("retrieval_source") or it.get("rrf_score") is not None:
            return True
        return it.get("score") is not None and it["score"] > 0
    items = [it for it in items if _hit(it)] + [it for it in items if not _hit(it)]
    want = max(1, int(final_k or 6))
    span = min(3, len(items))
    # 单文档语料：每文件配额退化成自残——库里只有一本书时 final_k=8
    # 也最多放 3 段。只有 1 个文件时跳过配额，按序取满 final_k。
    names = {str(it.get("file_name") or it.get("source") or "") for it in items}
    caps = (None,) if len(names) <= 1 else (per_doc_cap or 2, 3)
    for cap in caps:
        out, per_doc = [], {}
        for it in items:
            name = str(it.get("file_name") or it.get("source") or "")
            if cap and per_doc.get(name, 0) >= cap:
                continue
            per_doc[name] = per_doc.get(name, 0) + 1
            out.append(dict(it))
            if len(out) >= want:
                break
        if len(out) >= span:
            for i, it in enumerate(out, start=1):
                it["id"] = i
            return out
    for i, it in enumerate(out, start=1):
        it["id"] = i
    return out


def _ev_key(it):
    """去重键：有 chunk_id 用 chunk_id，没有就退回「文件 + 正文前 60 字」。"""
    cid = str(it.get("chunk_id") or "").strip()
    if cid:
        return "c:" + cid
    return "t:%s|%s" % (it.get("file_name") or it.get("source") or "",
                        str(it.get("content") or "")[:60])


def rerank(pool, ranked, final_k=6, per_doc_cap=3):
    """追问后重排：两路检索按名次融合，原候选池兜底。

    追问回答的是「具体条件」（学段、目标、预算），原问题负责把主体召回上来。
    只拿新条件再查一遍容易丢掉主体，只用原池又拿不到条件相关的新片段，
    所以按名次做倒数融合（RRF）：两路都靠前的排前面，只在一路出现的也能留下。
    """
    info, fused = {}, {}
    for lst in (ranked, pool):
        for i, it in enumerate(lst or []):
            if not isinstance(it, dict):
                continue
            key = _ev_key(it)
            fused[key] = fused.get(key, 0.0) + 1.0 / (60 + i + 1)
            info.setdefault(key, it)
    out, per_doc = [], {}
    # 单文档语料跳过每文件配额（同 _pick_diverse：一本书时配额只剩自残）
    cap_on = len({str(it.get("file_name") or it.get("source") or "")
                  for it in info.values()}) > 1
    for key, _ in sorted(fused.items(), key=lambda kv: -kv[1]):
        it = info[key]
        name = str(it.get("file_name") or it.get("source") or "")
        if cap_on and per_doc_cap and per_doc.get(name, 0) >= per_doc_cap:
            continue
        per_doc[name] = per_doc.get(name, 0) + 1
        out.append(dict(it))
        if len(out) >= max(1, int(final_k or 6)):
            break
    for i, it in enumerate(out, start=1):
        it["id"] = i
    return out


def answer_hint(extra, session_slots):
    """把家长补充的答案拼成一句可检索的补充条件。

    问句本身往往不含学段/目标（「高中语文推荐什么资源」里的「高中」来自追问），
    只拿原句重查会和第一轮完全一样，加了答案才把召回面推向具体条件。
    """
    vals = []
    for src in (extra, session_slots):
        for k, v in (src or {}).items():
            if not v or str(k).startswith("_"):
                continue
            v = str(v).strip()
            if v and v not in vals:
                vals.append(v)
    return "；".join(vals)[:120]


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


def rag_search(question, cfg, rid=None, hint=None, skip_coverage=False,
               top_k=None, per_doc_cap=None, agent=None):
    """检索一次，返回 (证据, 来源, 覆盖判定, 候选池)。

    证据是按覆盖判定清理过、并截到 final_k 的那几段；候选池是未过滤的全量召回，
    留给追问后重排补位。skip_coverage 用于追问后的二次检索：那一轮只负责补资料，
    不再重复跑一次覆盖判定（判定要抽槽位，花钱且慢）。
    agent 决定检索范围（桥接按 kb_scope.json 过滤 doc_ids）；不传 = 全量。
    """
    # 检索跑在线程池里，线程换了但 rid 是同一个：绑一下，日志才会落进同一问的文件
    if rid:
        qclog.bind(rid)
    rag = cfg.get("rag", {})
    if not rag.get("enabled") or not rag.get("url"):
        return mock_evidence(question), "mock", {"status": "skipped"}, []
    query = question if not hint else "%s（已知条件：%s）" % (question, hint)
    final_k = max(1, int(rag.get("final_k") or 6))
    try:
        payload = fill_tpl(rag.get("request_template") or {"query": "{query}"}, query)
        if isinstance(payload, dict):
            payload["top_k"] = int(top_k or rag.get("candidates") or payload.get("top_k") or 5)
            payload["per_doc_cap"] = int(per_doc_cap or rag.get("per_doc_cap") or 3)
            payload["retrieve_k"] = int(rag.get("retrieve_k") or 100)
            payload["quota"] = bool(rag.get("pool_quota", True))
            # 按官分流（ADR-0023）：升学政策官/职业探索导师走 hybrid（文号、
            # 政策术语、院校专业名密集），其余官保持 retrieval_mode。
            # 没配 by_agent 或 agent 不在表里 → 回退全局 retrieval_mode。
            by_agent = rag.get("retrieval_mode_by_agent") or {}
            mode = by_agent.get(str(agent or "")) or rag.get("retrieval_mode")
            if mode:
                payload["mode"] = str(mode)
            if agent:
                # 范围由桥接按 kb_scope.json 收敛；这里只做透传，不在应用侧猜语料归属
                payload["agent"] = str(agent)
            if rag.get("core_boost", True):
                cores = core_pages(agent)
                if cores:
                    payload["core_files"] = cores
            if skip_coverage:
                payload["skip_coverage"] = True
        limit = int(payload.get("top_k") or 8) if isinstance(payload, dict) else 8
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
        stats = raw.get("stats") if isinstance(raw, dict) else None
        if isinstance(stats, dict):
            # 桥接侧的检索账本（宽召回/配额/文件数/限流删除数）原样带回，供上层记账
            coverage["retrieval"] = stats
        items = normalize_items(arr, rag.get("field_map") or {}, limit=limit)
        # 向量支路空手时的降级，两层保险：
        # ① 新桥接会显式打 degraded 标志并置空 items；② 旧桥接没有标志，
        #    这里按「分数全 -1 且模式非 text」自查——那是向量检索空转、
        #    只剩字面匹配段的症状（11-12 10:38 实测这些段是数学/英语口语转录），
        #    照常返回会让生成侧拿错资料一本正经地答。两种都按「无资料」作答。
        mode_used = str((payload.get("mode") if isinstance(payload, dict) else "") or "vector").lower()
        all_fts = bool(items) and mode_used != "text" and all(
            it.get("score") is not None and it["score"] < 0 for it in items)
        if (isinstance(raw, dict) and raw.get("degraded")) or all_fts:
            LOG.warning("[%s] [rag] 向量检索故障（degraded），不使用字面匹配段，按「无资料」作答", rid or "-")
            deg_cov = {"status": "degraded", "subjects": [], "attributes": [],
                       "missing": [], "usable_scope": [], "subject_match": {}}
            if isinstance(stats, dict):
                deg_cov["retrieval"] = stats
            return [], "rag-degraded", deg_cov, []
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
        final_per_doc = max(1, int(rag.get("final_per_doc_cap") or 2))
        return _pick_diverse(kept, final_k, final_per_doc), "rag", coverage, items
    except Exception as exc:
        LOG.warning("[%s] [rag] 调用失败：%s: %s | 已降级为内置示例资料", rid or "-", type(exc).__name__, exc)
        return mock_evidence(question), "mock-fallback", {"status": "skipped"}, []


# 制度类词根：判「这句话在问规则还是问方法」。缺一个词，时效闸门就整条失效
# （「等级考赋分怎么算」原来被判 is_policy=false，直接跳过时效校验）。
POLICY_WORDS = ["入学", "升学", "政策", "派位", "学区", "划片", "招生", "报名", "录取", "摇号",
                "中考", "小升初", "选科", "志愿", "高考", "选考", "等级考", "合格考", "学考",
                "赋分", "批次", "投档", "位次", "一分一段", "再选科目", "首选科目",
                "必选", "科目要求"]


# 总览页兜底清单（data/kb_core.json）：只在检索没召回这些页时由桥接定向补位，
# 不改变 agent 的可检索范围。按 mtime 热重载，改完下次检索即生效。
_CORE = {"mtime": None, "map": {}}


def core_pages(agent):
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "kb_core.json")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return []
    if _CORE["mtime"] != mt:
        try:
            with open(path, encoding="utf-8") as f:
                decl = json.load(f)
            _CORE.update(mtime=mt, map={k: [x for x in (v or []) if isinstance(x, str)]
                                     for k, v in decl.items() if not k.startswith("_")})
        except (OSError, ValueError):
            return []
    m = _CORE["map"]
    return m.get(str(agent or "")) or m.get("default") or []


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
