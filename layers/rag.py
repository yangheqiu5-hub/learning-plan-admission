# -*- coding: utf-8 -*-
"""检索与依据链：RAG 桥接调用、离线模拟语料、时效闸门、免责分级。

这一层对上层暴露：
    rag_search(question, cfg, rid, hint=None) -> (evidence, source, coverage, pool)
    put_evidence(qid, evidence, src, coverage, pool) / cached_evidence(qid)
    rerank(pool, ranked, final_k, per_doc_cap) -> evidence
    validity_gate(question, evidence) -> gate
    disclaimer_for(question, agent) -> "POLICY" | "MEDICAL" | "GENERAL"

R2 应用侧模型挑证（v9 §5 + v9.1 增补）：分类召回响应（admission/career 且
rag.category_recall.enabled）才走 _pick_evidence——候选整池送挑证（coverage
之前，coverage 状态降级为随候选传给模型的标注，不做段级删除），挑证后按无资料
纪律做最终校验；失败回退规则序（类目交错 + 分数序）。挑证是应用侧 HTTP 调用，
桥接保持纯检索、无 LLM 依赖。

R3 证据分层（v9 §6）：挑证路径才附带摘要区——池中未挑中的条目按分数取 top
rag.evidence.digest_k 条（0=关，缺省），裁成「文件名（或章节标题）+ 首
digest_clip 字」，随 coverage["digest"] 带出；渲染层（prompt.py digest_block）
负责「不参与引用编号」标注与引用范围硬约束。非挑证路径与开关关时都不带该键，
行为与现状完全一致（回归底线）。

F1+F2 文件级检索（实验分支 exp/spec-file-catalog）：rag.file_select.enabled 时，
检索前先按 data/kb_files.jsonl 的规则短名单（layers/file_catalog.py）挑 ≤20 份
文件，随请求下发 bridge 的 files 参数，只在这些文件里召回；与分类召回/核心页
补位互斥（两种相反的召回策略）。短名单为空或桥接零命中时显式回退 v9 路径
（E-11 日志 + coverage.file_select.mode=fallback），只重试一次。追问轮
（skip_coverage 或 pick=False）不启用文件模式。
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from functools import wraps

import qclog

_UNI_FILES_CACHE = {}
LOG = qclog.get("app")

# 本机桥接强制直连：系统代理（Clash 等）开启过再退出后，进程里缓存的 opener
# 仍会把 127.0.0.1 的请求发往代理端口，检索会静默退化成 mock-fallback
# （2026-11-25 实测：WinError 10061，日志只有 E-04 来源=mock-fallback）。
# 远端桥接保持默认代理行为，不影响 lan-share 配置。
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def open_bridge(target, timeout=30):
    """打开桥接连接：本机地址直连，其余地址沿用进程默认代理。"""
    url = target.full_url if hasattr(target, "full_url") else target
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return _DIRECT_OPENER.open(target, timeout=timeout)
    return urllib.request.urlopen(target, timeout=timeout)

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


def normalize_items(items, field_map, limit=8, keep_category=False):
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
                # chunk 级类型标签（chunk-types 计划）：桥接返回列表，兼容旧索引
                # 缺键与串格式；归一化丢了它，M3 的 _ensure_types 就永远判定「缺失」
                "chunk_types": (it.get("chunk_types")
                                if isinstance(it.get("chunk_types"), list)
                                else [t for t in str(it.get("chunk_types") or "").split(",") if t]),
            })
            # 分类召回路径把桥接的 category 透传给挑证（R2）；其余路径不带该键，
            # 归一化结果与现状一致（回归底线）
            if keep_category and it.get("category") is not None:
                out[-1]["category"] = str(it["category"])
        else:
            out.append({"id": i + 1, "title": "片段 %d" % (i + 1), "content": clip_sentence(it, 1200), "source": "", "year": "", "publish_date": "", "org": "", "doc_no": "", "credibility": "", "links": [], "score": None, "rrf_score": None, "retrieval_source": "", "subject_match": None, "chunk_id": "", "file_name": "", "section_title": "", "is_section": False, "chunk_types": []})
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


# 问句需要什么类型的证据（chunk-types 计划 M3）：只认机器可判的说法，不猜意图。
# 命中即认为该题需要这一类；证据里没有同类片段时才去候选池补，最多 2 段。
NEED_CUES = {
    "数据": ("怎么算", "多少分", "几分", "档位", "赋分", "换算", "比例"),
    "定义": ("是什么", "定义", "区别", "哪种", "模式", "含义"),
    "依据": ("依据", "政策", "文件", "规定", "通知", "官方"),
}


def _needed_types(question):
    q = str(question or "")
    return {t for t, cues in NEED_CUES.items() if any(c in q for c in cues)}


def _ensure_types(question, evidence, pool, rag, rid="-", coverage=None):
    """按「问句需要 + 证据缺失」补 1—2 段同类型片段（chunk-types 计划 M3）。

    触发条件是机器可判定的：问句命中 NEED_CUES、且 evidence 里没有任何同
    chunk_types 的片段。补位只从本次候选池取，按分数降序、不重复；补满
    final_k 后在分数更低时替换最低分段。开关 rag.type_backfill 关闭时原样
    返回（模板默认关）。这是「提高概率」不是保证：类别判错只可能多补一段，
    不会顶掉比它分高的证据。

    触发结果写回 coverage["type_backfill"]（一句可展示的账），server.py 据此
    在 /api/prepare 的 trace 里追加 T-03 行；没触发就一个键都不多。
    """
    if not (rag or {}).get("type_backfill"):
        return evidence
    need = _needed_types(question)
    if not need:
        return evidence
    have = set()
    for it in evidence or []:
        have.update(it.get("chunk_types") or [])
    missing = need - have
    if not missing:
        return evidence
    seen = {_ev_key(it) for it in evidence or []}
    picked = []
    for it in sorted(pool or [], key=lambda x: -float(x.get("score") or 0)):
        if _ev_key(it) in seen:
            continue
        if not (set(it.get("chunk_types") or []) & missing):
            continue
        marked = dict(it)
        marked["type_backfill"] = True
        picked.append(marked)
        seen.add(_ev_key(it))
        if len(picked) >= 2:
            break
    if not picked:
        note = "需要=%s 缺失=%s 池中无可补段" % ("/".join(sorted(need)), "/".join(sorted(missing)))
        if isinstance(coverage, dict):
            coverage["type_backfill"] = note
        LOG.info("[%s] [rag] T-03 类型补位 | %s", rid or "-", note)
        return evidence
    before = len(evidence or [])
    limit = max(1, int(rag.get("final_k") or 6))
    out = list(evidence or [])
    room = max(0, limit - len(out))
    added = 0
    take = picked[:room]
    out.extend(take)
    added += len(take)
    for add in picked[room:]:
        cand = [i for i, it in enumerate(out) if not it.get("type_backfill")]
        if not cand:
            break
        idx = min(cand, key=lambda i: float(out[i].get("score") or 0))
        if float(out[idx].get("score") or 0) < float(add.get("score") or 0):
            out[idx] = add
            added += 1
    for i, it in enumerate(out, start=1):
        it["id"] = i
    # 补=实际插入段数：满额且候选分数低于现有证据时是 0——「想补」不等于「补进去了」。
    note = "需要=%s 缺失=%s 补=%d 段（证据 %d→%d）" % (
        "/".join(sorted(need)), "/".join(sorted(missing)), added, before, len(out))
    if isinstance(coverage, dict):
        coverage["type_backfill"] = note
    LOG.info("[%s] [rag] T-03 类型补位 | %s", rid or "-", note)
    return out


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


_ROSTER_Q_RE = re.compile(
    r"(哪些|什么|哪个|哪几).{0,6}(大学|学校|院校|高校)"
    r"|(大学|学校|院校|高校).{0,4}(能上|有哪些|名单|排名|实力|强|优势)|A\+")


def _uni_card_files():
    """学科名 → 院校优势卡文件名（data/kb_files.jsonl 里 rel 含「院校优势」的学科卡）。"""
    if _UNI_FILES_CACHE:
        return _UNI_FILES_CACHE
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "kb_files.jsonl")
    out = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                rel = str(row.get("rel") or "")
                title = str(row.get("title") or "")
                if "院校优势" not in rel or not title[:2].isdigit():
                    continue
                name = title.split("-", 1)[-1]
                if name.endswith("-学科优势"):
                    name = name[: -len("-学科优势")]
                if name:
                    out[name] = str(row.get("file") or "")
    except Exception:
        return {}
    if out:
        _UNI_FILES_CACHE.update(out)
    return out


# 学科评估档位段（A+/A/A- 名单）：双一流段不算——参评规模那句也带「A+」字样，按字面判会误认
_GRADE_TXT_RE = re.compile(r"^#{0,4}\s*(A\+\s*高校|A\s*高校|A-\s*高校)", re.M)


def _roster_recall(question, items, rag, agent, payload, send, rid, limit, keep_category=False):
    """问院校名单时，按问句点名的学科补一轮定向检索，把该卡的档位名单段并入候选池。

    背景（2026-12-14 云端实测）：家长问「物理学和生物学两个方向有哪些大学」，
    宽召回里生物学只召回「双一流+参评规模」段，A+/A/A- 段根本不在池里——桥接
    `_ensure_roster` 只能换池内已有的段，换不进来。这里按学科名补一轮：查询串
    带档位标题、只收该学科卡的档位名单段、放池首；下游挑证/配额照常走。
    补不到就原样返回，不影响主路径。
    """
    q = str(question or "")
    if not _ROSTER_Q_RE.search(q):
        return items
    files = _uni_card_files()
    if not files:
        return items
    subs = [s for s in sorted(files, key=len, reverse=True) if s in q][:2]
    if not subs:
        return items
    extra = []
    for s in subs:
        fname = files[s]
        if any(fname and fname in str(it.get("source") or it.get("file_name") or "")
               and _GRADE_TXT_RE.search(str(it.get("content") or ""))
               for it in items):
            continue
        p2 = dict(payload or {})
        p2.pop("files", None)
        p2.pop("category_recall", None)
        p2["query"] = "%s 学科评估 A+ 高校 A 高校 A- 高校 名单" % s
        p2["top_k"] = 4
        p2["per_doc_cap"] = 4
        try:
            raw2 = send(p2)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("[%s] [rag] 院校名单补召回失败（%s）：%s", rid or "-", s, exc)
            continue
        arr2 = []
        if isinstance(raw2, dict):
            for k in ("items", "results", "data"):
                v = raw2.get(k)
                if isinstance(v, list):
                    arr2 = v
                    break
        for it in normalize_items(arr2, rag.get("field_map") or {}, limit=6,
                                  keep_category=keep_category):
            if fname not in str(it.get("source") or it.get("file_name") or ""):
                continue
            if not _GRADE_TXT_RE.search(str(it.get("content") or "")):
                continue
            extra.append(it)
            break
    if not extra:
        return items
    merged = extra + list(items)
    for i, it in enumerate(merged):
        it["id"] = i + 1
    if rid:
        LOG.info("[%s] [rag] 院校名单补召回 | %s | +%d 段", rid, "、".join(subs), len(extra))
    return merged


def rag_search(question, cfg, rid=None, hint=None, skip_coverage=False,
               top_k=None, per_doc_cap=None, agent=None, pick=None, target_mode=None):
    """检索一次，返回 (证据, 来源, 覆盖判定, 候选池)。

    证据是按覆盖判定清理过、并截到 final_k 的那几段；候选池是未过滤的全量召回，
    留给追问后重排补位。skip_coverage 用于追问后的二次检索：那一轮只负责补资料，
    不再重复跑一次覆盖判定（判定要抽槽位，花钱且慢）。
    agent 决定检索范围（桥接按 kb_scope.json 过滤 doc_ids）；不传 = 全量。
    pick 是 R2 挑证开关：None=自动（仅分类召回响应 + rag.pick.enabled 时挑证）；
    False=强制不挑证——追问轮复用首轮挑证结果，不再花挑证调用（v9 §5）。
    """
    # 检索跑在线程池里，线程换了但 rid 是同一个：绑一下，日志才会落进同一问的文件
    if rid:
        qclog.bind(rid)
    rag = cfg.get("rag", {})
    if not rag.get("enabled") or not rag.get("url"):
        return mock_evidence(question), "mock", {"status": "skipped"}, []
    query = question if not hint else "%s（已知条件：%s）" % (question, hint)
    final_k = max(1, int(rag.get("final_k") or 6))
    # 题型化证据预算（2026-11-25）：政策事实题要念数字、覆盖「模式/计分赋分/
    # 时间门槛/专业要求/组合策略」五段，固定 8 段常把整表挤掉；其它题型维持
    # final_k。最终仍受桥接 30 段上限与提示词预算约束。
    if any(w in str(question or "") for w in POLICY_WORDS):
        final_k = max(final_k, int(rag.get("final_k_policy") or final_k))
    # 文件级检索（F2）配置：enabled/catalog/shortlist/min_files。开关关 = 完全走
    # v9 现路径（分类召回 + 核心页补位），一个字节都不变。
    fs_cfg = rag.get("file_select") or {}
    file_mode = False
    file_info = {}
    try:
        payload = fill_tpl(rag.get("request_template") or {"query": "{query}"}, query)
        if isinstance(payload, dict):
            payload["top_k"] = int(top_k or rag.get("candidates") or payload.get("top_k") or 5)
            payload["per_doc_cap"] = int(per_doc_cap or rag.get("per_doc_cap") or 3)
            payload["retrieve_k"] = int(rag.get("retrieve_k") or 100)
            payload["quota"] = bool(rag.get("pool_quota", True))
            # 按官分流（ADR-0023）：高中选科官/职业探索导师走 hybrid（文号、
            # 政策术语、院校专业名密集），其余官保持 retrieval_mode。
            # 没配 by_agent 或 agent 不在表里 → 回退全局 retrieval_mode。
            by_agent = rag.get("retrieval_mode_by_agent") or {}
            mode = by_agent.get(str(agent or "")) or rag.get("retrieval_mode")
            if mode:
                payload["mode"] = str(mode)
            if agent:
                # 范围由桥接按 kb_scope.json 收敛；这里只做透传，不在应用侧猜语料归属
                payload["agent"] = str(agent)
            # 文件级检索（F2）：先挑文件、再在文件内取段。与分类召回/核心页补位
            # 互斥——“全库按类取样”和“收窄到 ≤20 份文件”是相反的召回策略，
            # 同时下发只会互相打架（桥接见 files 也会丢掉 category_recall）。
            if fs_cfg.get("enabled") and not skip_coverage and pick is not False:
                from layers.file_catalog import shortlist
                sl_stats = {}
                selected = shortlist(question, agent, cfg, stats=sl_stats)
                if selected:
                    # 两段式第二段（rag.file_select.llm，用户拍板 2026-11-23）：
                    # LLM 从短名单精挑 ≤top_files 份；失败发全短名单兜底
                    # ——两段式的下限=第一段短名单，不回退全范围。
                    short_n = len(selected)
                    picked2, llm_info = _pick_files_llm(question, agent, selected,
                                                        rag, cfg, rid)
                    if picked2:
                        selected = picked2
                    llm_mode = (llm_info or {}).get("llm_mode") or "off"
                    payload["files"] = selected
                    file_mode = True
                    cores = set(core_pages(agent))
                    file_info = {"enabled": True, "n": len(selected),
                                 "rule_n": short_n, "llm_mode": llm_mode,
                                 "files": list(selected)}
                    for _k in ("noncore_n", "top_score"):
                        if sl_stats.get(_k) is not None:
                            file_info["rule_" + _k] = sl_stats[_k]
                    if sl_stats.get("gate"):
                        file_info["rule_gate"] = sl_stats["gate"]
                    for _k in ("picked", "core_added", "reason", "elapsed"):
                        if (llm_info or {}).get(_k) is not None:
                            file_info[_k] = llm_info[_k]
                    if llm_mode == "model":
                        LOG.info("[%s] [rag] E-11 两段式 | 短名单=%d 份 | LLM 选=%d 份 | 核心页并入=%d | 下发=%d 份 | reason=%s | elapsed=%s",
                                 rid or "-", short_n, llm_info.get("picked") or 0,
                                 llm_info.get("core_added") or 0, len(selected),
                                 llm_info.get("reason") or "-",
                                 llm_info.get("elapsed"))
                    elif llm_mode == "fallback":
                        LOG.info("[%s] [rag] E-11 两段式 | 短名单=%d 份 | LLM 段失败（%s）→ 规则兜底全名单 %d 份",
                                 rid or "-", short_n,
                                 llm_info.get("reason") or "-",
                                 llm_info.get("picked") or 0)
                    else:
                        LOG.info("[%s] [rag] E-11 文件短名单（纯规则）| 选中=%d | 核心=%d",
                                 rid or "-", len(selected),
                                 sum(1 for f in selected if f in cores))
                else:
                    gate = sl_stats.get("gate") or ""
                    weak = gate in ("too-few-hits", "core-only", "weak-top")
                    reason = "weak-hit gate" if weak else "shortlist empty"
                    file_info = {"enabled": True, "mode": "fallback",
                                 "reason": reason, "gate": gate or "-"}
                    for _k in ("rule_n", "noncore_n", "top_score"):
                        if sl_stats.get(_k) is not None:
                            file_info["rule_" + _k] = sl_stats[_k]

                    def _dash(v):
                        return "-" if v is None else v
                    LOG.info("[%s] [rag] E-11 文件短名单回退 | reason=%s | gate=%s | rule_n=%s noncore=%s top=%s",
                             rid or "-", reason, gate or "-", _dash(sl_stats.get("rule_n")),
                             _dash(sl_stats.get("noncore_n")), _dash(sl_stats.get("top_score")))
            if not file_mode and rag.get("core_boost", True):
                cores = core_pages(agent)
                if cores:
                    payload["core_files"] = cores
            # 分类召回（R1，ADR-0024）：仅 admission/career 且开关开时下发配额；
            # learning/talent/其他官永不下发（按官隔离不拆）。不带该参数的桥接
            # 请求路径与现状完全一致。
            quotas = _category_quotas(rag.get("category_recall"))
            if not file_mode and quotas and str(agent or "") in _CATEGORY_AGENTS:
                payload["category_recall"] = quotas
            if skip_coverage:
                payload["skip_coverage"] = True
        limit = int(payload.get("top_k") or 8) if isinstance(payload, dict) else 8
        headers = {"Content-Type": "application/json"}
        headers.update(rag.get("headers") or {})

        def _send(p):
            """发一次请求，返回解析后的 dict（不含 arr/coverage 的二次加工）。"""
            body = json.dumps(p, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(rag["url"], data=body, headers=headers,
                                         method=rag.get("method", "POST"))
            with open_bridge(req, timeout=rag.get("timeout", 30)) as resp:
                return json.loads(resp.read().decode("utf-8", "ignore"))

        def _unpack(raw_obj):
            """dict -> (arr, coverage, stats)；三者的缺省口径与旧版逐字段一致。"""
            a = get_path(raw_obj, rag.get("response_path")) if rag.get("response_path") else None
            if not isinstance(a, list):
                a = first_list(raw_obj) or []
            cov = raw_obj.get("coverage") if isinstance(raw_obj, dict) else None
            if not isinstance(cov, dict):
                cov = {"status": "skipped"}
            st = raw_obj.get("stats") if isinstance(raw_obj, dict) else None
            if isinstance(st, dict):
                # 桥接侧的检索账本（宽召回/配额/文件数/限流删除数）原样带回，供上层记账
                cov["retrieval"] = st
            return a, cov, st

        raw = _send(payload)
        arr, coverage, stats = _unpack(raw)
        if file_mode and not arr:
            # 文件短名单零命中：显式回退 v9 的分类召回（只重试一次，不循环）。
            # 桥接对 0 命中返回空而不是扩范围，回退的决定权在这里。
            LOG.warning("[%s] [rag] E-11 文件短名单零命中，回退 v9 分类召回", rid or "-")
            payload.pop("files", None)
            file_mode = False
            file_info.update({"mode": "fallback", "reason": "empty result"})
            if rag.get("core_boost", True):
                cores = core_pages(agent)
                if cores:
                    payload["core_files"] = cores
            quotas = _category_quotas(rag.get("category_recall"))
            if quotas and str(agent or "") in _CATEGORY_AGENTS:
                payload["category_recall"] = quotas
            raw = _send(payload)
            arr, coverage, stats = _unpack(raw)
        # 挑证路径判定（v9.1）：桥接响应带分类召回标记（items 带 category /
        # stats 带 category_recall）且 rag.pick 开 → 候选池整段送挑证（coverage
        # 之前，不做段级删除）。追问轮（skip_coverage=True 或 pick=False）与
        # 未开分类召回的请求一律走原路径，行为与现状完全一致（回归底线）。
        pick_marked = (isinstance(stats, dict)
                       and isinstance(stats.get("category_recall"), dict)) or (
            isinstance(arr, list)
            and any(isinstance(it, dict) and "category" in it for it in arr))
        use_pick = (pick is not False
                     and bool((rag.get("pick") or {}).get("enabled"))
                     and (pick_marked or file_mode)
                     and not skip_coverage and bool(arr))
        # 挑证要把约 56 条候选（配额和+补位段）整池带上：normalize 的 top_k 截断
        # 只对原路径生效
        items = normalize_items(arr, rag.get("field_map") or {},
                                limit=max(limit, len(arr)) if use_pick else limit,
                                keep_category=use_pick)
        if file_mode:
            # 文件模式的类目不来自桥接（桥接只按类目表给 category），这里按
            # 目录表补 C/P/D/I：挑证的 spread 与兜底 1 全靠这个字段。
            from layers.file_catalog import category_of
            for it in items:
                name = str(it.get("file_name") or it.get("source") or "")
                it["category"] = category_of(name.replace("\\", "/").rsplit("/", 1)[-1])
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
        items = _roster_recall(question, items, rag, agent, payload, _send, rid, limit,
                               keep_category=use_pick)
        if use_pick:
            # v9.1：分类召回的候选整池直接送挑证（coverage 之前），coverage 状态
            # 降级为随候选传给挑证模型的标注信息，不做段级删除；挑证后按现状的
            # 无资料纪律做最终校验（degraded 语义不变，挑空 → 按无资料作答）。
            evidence, pinfo = _pick_evidence(question, items, coverage, rag, cfg,
                                             rid, final_k, file_mode=file_mode,
                                             target_mode=target_mode)
            coverage = dict(coverage)
            if evidence:
                if coverage.get("status") == "none":
                    # 桥接判定 none 被挑证推翻：模型在整池里挑到了可用证据，
                    # 状态降级为 partial（none 会让下游写成「按无资料作答」）
                    coverage["status"] = "partial"
                    LOG.info("[%s] [rag] 覆盖判定 none 被挑证推翻（挑到 %d 段），降级为 partial",
                             rid or "-", len(evidence))
            else:
                coverage["status"] = "none"
                LOG.warning("[%s] [rag] 挑证挑空（候选 %d 段均不可用），按「无资料」作答",
                            rid or "-", len(items))
            coverage["pick"] = pinfo
            coverage["pick_mode"] = pinfo.get("mode")
            LOG.info("[%s] [rag] 挑证 | mode=%s | 挑 %d/%d 段 | spread=%s | reason=%s | 分数补足=%d | 兜底1=%d 处",
                     rid or "-", pinfo.get("mode"), len(evidence), len(items),
                     json.dumps(pinfo.get("spread") or {}, ensure_ascii=False),
                     pinfo.get("reason") or "-", pinfo.get("backfill") or 0,
                     len(pinfo.get("category_fallback") or []))
            # R3 摘要区（v9 §6）：只挑证路径产生——池中未挑中的条目按分数取 top
            # digest_k（rag.evidence.digest_k，0=关），随 coverage["digest"] 带出；
            # 开关关/非挑证路径/挑空时不带该键，行为与 C 组完全一致（回归底线）
            digest = _build_digest(items, evidence, rag)
            if digest:
                coverage["digest"] = digest
                LOG.info("[%s] [rag] 摘要区 | 资料线索 %d 条（库内相关但未展开，不参与引用编号）",
                         rid or "-", len(digest))
            if file_info:
                coverage["file_select"] = file_info
            return _ensure_types(question, evidence, items, dict(rag, final_k=final_k), rid, coverage), "rag", coverage, items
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
        if file_info:
            coverage = dict(coverage)
            coverage["file_select"] = file_info
        final_ev = _pick_diverse(kept, final_k, final_per_doc)
        return _ensure_types(question, final_ev, kept, dict(rag, final_k=final_k), rid, coverage), "rag", coverage, items
    except Exception as exc:
        # ADR-0075：桥接未就绪/调用失败时**不再**返回内置示例资料。示例资料与问题
        # 无关（注意力/作业拖拉/错题），模型照它作答会零引用、还给出看似有据的
        # 具体名词——家长无从察觉是降级（2026-12-09 启动窗口 503 实测）。
        # 改为空证据 + coverage=degraded：提示词走「本次没有拿到可用参考资料」
        # 分支，只给方法与问题清单，不得编引用编号、不得用示例资料冒充依据。
        LOG.warning("[%s] [rag] 调用失败：%s: %s | 检索不可用，本轮按无资料作答", rid or "-", type(exc).__name__, exc)
        return [], "rag-degraded", {"status": "degraded", "missing": []}, []


# 制度类词根：判「这句话在问规则还是问方法」。缺一个词，时效闸门就整条失效
# （「等级考赋分怎么算」原来被判 is_policy=false，直接跳过时效校验）。
POLICY_WORDS = ["入学", "升学", "政策", "派位", "学区", "划片", "招生", "报名", "录取", "摇号",
                "中考", "小升初", "选科", "志愿", "高考", "选考", "等级考", "合格考", "学考",
                "赋分", "批次", "投档", "位次", "一分一段", "再选科目", "首选科目",
                "必选", "科目要求",
                # 选科制度的口语说法：「北京3+3模式下六选三有哪些组合」原来词根一个都不中，
                # 被判给「升学路径官」（语料 5 份）→ 覆盖 none → 0 段。这几个词只描述
                # 选科制度本身，不会误伤学习方法与职业探索类问题。
                "3+3", "3＋3", "3 + 3", "六选三", "6选3", "6 选 3", "选考组合", "科目组合",
                "物化捆绑", "物化同选", "专业覆盖率", "选考科目要求",
                # 2026-11-23 20 题评测：口语组合名与物化双选被 career 的「专业/组合」
                # 抢走走标准流（Q2「理工专业」/Q14「物化双选」/Q17「史政地」——语料域
                # 全错成规划长文）。这些词只出现在选科决策语境，职业探索题不会用。
                "物化双选", "物化生", "物化政", "物化地", "史政地", "史政生", "史地政",
                "纯文组合", "理工专业", "报专业", "选科组合",
                # ADR-0058：只按问题字眼判「是不是政策题」（不再按 admission 官兜底），
                # 补一个选科要求的口语变体。「必须选」只出现在选科要求语境，
                # 「选什么科目」「哪些科目」不补——「哪些科目比较吃力」「各科目时间怎么排」
                # 这类学习方法题会被误伤。
                "必须选",
                # 2026-12-18 升学政策入口：幼小初材料/身份类词。dispatch 侧已不消费
                # 本表（抢占改按 manifest keywords，只留 rag 侧 is_policy/final_k_policy），
                # 这里补词只影响政策题判定——「四证里的在京务工就业材料要社保缴到
                # 什么时候」原来被判非政策题（V-03 skip、D-05 GENERAL、政策题证据预算不生效）。
                "四证", "社保", "务工", "居住证", "非京籍", "信息采集", "审核细则", "入学材料"]


# ── R2 应用侧模型挑证（v9 §5 + v9.1 增补）───────────────────────────
# 仅当「桥接响应带分类召回标记 + rag.pick.enabled」时激活（见 rag_search）；
# 挑证是应用侧 HTTP 调用（复用 core.llm），桥接不引入任何 LLM 依赖。

# 分类召回只在升学/职业两官下发（ADR-0024：learning/talent 保持 kb_scope 隔离）
_CATEGORY_AGENTS = ("admission", "career")

# 兜底 1 词表（沿用 POLICY_WORDS 的词表思路）：问「职业/干什么」→ 大典(D)与
# 集成电路(I)；问「政策/赋分/选科」→ 选科(C)（直接复用 POLICY_WORDS）；
# 问「方法/规划」→ 学科规划(P)。只在挑证结果某类为 0 且词表指向该类时触发。
PICK_CAT_WORDS = {
    ("D", "I"): ["职业", "干什么", "做什么", "干嘛", "岗位", "薪资", "工资", "就业", "挣钱",
                 "上班", "打工", "大典", "程序员", "工程师", "医生", "医师", "护士", "教师",
                 "律师", "集成电路"],
    ("P",): ["方法", "规划", "怎么学", "怎么练", "怎么安排", "提升", "时间管理", "学习习惯"],
}

# 规则序（回退口径）的类目交错节奏：C4 : P2 : D1 : I1 起，不够 final_k 再来一轮
_RULE_ROUND = (("C", 4), ("P", 2), ("D", 1), ("I", 1))

# 兜底 1 触发时「空 pick 且 reason 说明」的接受词（模型明说不相关/不足才认挑空）
_EMPTY_PICK_WORDS = ("不足", "无关", "不相关", "没有相关")


def _category_quotas(cr_cfg):
    """分类召回配额：缺省 C24/P12/D12/I8；开关关/配置非法返回 None（不下发）。"""
    if not isinstance(cr_cfg, dict) or not cr_cfg.get("enabled"):
        return None
    raw = cr_cfg.get("quotas")
    if not isinstance(raw, dict) or not raw:
        raw = {"C": 24, "P": 12, "D": 12, "I": 8}
    out = {}
    for k, v in raw.items():
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0:
            out[str(k)] = n
    return out or None


def _pick_score(it):
    """排序分：向量/融合分优先；没有分（0 分整节段）按 0 算，缺分不垫底成负。"""
    v = it.get("score")
    return float(v) if isinstance(v, (int, float)) else 0.0


def _spread_of(items, picked_ids):
    """挑证结果的类目分布（C/P/D/I 各挑几条）。"""
    ids = set(picked_ids or [])
    cats = {}
    for it in items or []:
        if it.get("id") in ids:
            c = str(it.get("category") or "?")
            cats[c] = cats.get(c, 0) + 1
    return cats


def _rule_pick(items, final_k=8):
    """规则序（回退口径）：类目交错 + 分数序，C4:P2:D1:I1 起取 8（v9 §5）。

    类内按分数降序；某类取空就跳过；未识别类别的段（防御层，正常分类召回
    不会出现）排在四类之后按分数补位。不做每文件限段——池子在桥接侧已按
    per_doc_cap 限过（类内 _cap_per_doc）。
    """
    by_cat = {}
    for it in items or []:
        by_cat.setdefault(str(it.get("category") or "?"), []).append(it)
    # 未识别类别（缺 category 或四类之外的段，防御层）：排在四类之后按分数补位
    known = {c for c, _ in _RULE_ROUND}
    extra = []
    for cat in list(by_cat):
        if cat not in known:
            extra.extend(by_cat.pop(cat))
    extra.sort(key=_pick_score, reverse=True)
    for lst in by_cat.values():
        lst.sort(key=_pick_score, reverse=True)
    want = max(1, int(final_k or 8))
    out = []
    while len(out) < want:
        added = False
        for cat, n in _RULE_ROUND:
            take_n = min(n, want - len(out))
            rest = by_cat.get(cat) or []
            take, by_cat[cat] = rest[:take_n], rest[take_n:]
            out.extend(take)
            added = added or bool(take)
            if len(out) >= want:
                break
        if not added:
            break
    out.extend(extra[:max(0, want - len(out))])
    return out


def _extract_pick_json(text):
    """从模型回复里抠出 JSON 对象；抠不到/解析失败返回 None（上层据此回退）。"""
    s = str(text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s.strip())
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        obj = json.loads(s[i:j + 1])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _pick_cover_note(status):
    """整体覆盖状态 → 给挑证模型的一句话标注（v9.1：降级为标注信息）。"""
    return {
        "full": "已有证据覆盖问题全部要素",
        "partial": "只有部分证据覆盖问题主体，其余可能是相邻主题",
        "none": "判定认为没有证据覆盖问题主体（该判定有误杀先例，仅供参考，最终由你判断）",
        "skipped": "未做覆盖判定",
    }.get(str(status or ""), "未做覆盖判定")


def _pick_lines(items):
    """候选清单行：编号 | 类别 | 文件名：章节 | 首 80 字 | 范围/制度/来源 | 覆盖标注。"""
    lines = []
    for it in items or []:
        head = "%s：%s" % (it.get("file_name") or it.get("source") or it.get("title") or "",
                           it.get("section_title") or it.get("title") or "")
        body = re.sub(r"\s+", " ", str(it.get("content") or ""))[:80]
        sm = it.get("subject_match")
        mark = "主体匹配" if sm is True else ("未命中" if sm is False else "未判定")
        mode_txt = str(it.get("system_mode") or "未标注")
        if it.get("training"):
            mode_txt += "·通用培训资料（非官方）"
        elif it.get("scope_display"):
            mode_txt += "·" + str(it.get("scope_display"))[:24]
        lines.append("%s | %s | %s | %s | %s | %s" % (
            it.get("id"), str(it.get("category") or "?"), head, body, mode_txt, mark))
    return lines


def _annotate_modes(items):
    """ADR-0100：给候选补制度/来源标注（目录表元数据优先，运行时推缺省，不删条目）。"""
    try:
        from core.answer_gate import (display_scope, evidence_mode,
                                      is_training_source, scope_of)
        from layers.file_catalog import row_of
    except Exception:
        return items
    for it in items or []:
        name = str(it.get("file_name") or it.get("source") or "")
        meta = row_of(name)
        sc = str(it.get("scope") or meta.get("scope") or scope_of(name) or "")
        it["scope"] = sc
        # 目录表里的 system_mode/source_tier 比运行时按文件名猜更权威：
        # 桥接证据不带 scope/system_mode/source_tier，这里直接落目录元数据。
        it["system_mode"] = str(it.get("system_mode") or meta.get("system_mode")
                                or evidence_mode(it, sc) or "")
        it["training"] = bool(it.get("training")
                              or meta.get("source_tier") == "non_official_training"
                              or is_training_source(it))
        it["scope_display"] = str(it.get("scope_display") or meta.get("display_scope")
                                  or display_scope(sc) or "")
    return items


PICK_PROMPT = """你是资料挑选员。下面是一次知识库检索的候选清单和家长的问题，请挑出最能直接支撑回答该问题的资料。

【家长问题】{question}

【整体覆盖判定】{cover}
【判定缺失的要素】{missing}
{policy_note}
【类别说明】C=选科政策　P=学科规划　D=职业大典　I=集成电路
【覆盖标注】主体匹配=与问题主体相关；未命中=桥接判定与问题主体不相关（该判定有误杀先例，仅供参考）；未判定=无标注。

【候选清单】编号 | 类别 | 文件名：章节 | 开头内容 | 范围/制度/来源 | 覆盖标注
{lines}

【挑选规则】
1. 只挑能直接支撑回答该问题的条目，最多 {final_k} 条。
2. 不要因为某类条目多就多挑该类；问题同时涉及政策与职业时，相关类别都要有代表。
3. 都不相关则 pick 为空数组，并在 reason 里说明（如「资料不足」）。
4. spread 填每类各挑了几条（没挑的类填 0）。
5. answerable 判「候选资料加起来能不能直接回答问题」，与「相关性」分开判断：
   full=有能直接支撑答案的内容；partial=相关但只覆盖一部分（多数问题的正常情况，
   拿不准就填 partial）；no=没有任何内容能支撑答案——资料与话题沾边不等于能答
   （如问「××是什么」，资料只有条文没有定义，算 no）。missing 在非 full 时
   填缺什么（如「缺官方定义」），full 填空串。
6. **province_ok 判「这些资料里有没有该省的官方政策依据」**（ADR-0069）：
   家长问的是某个省，但候选资料可能是**别的省**的制度文件（如问广东，候选里全是
   北京的制度定性、挂着北京市招生规定出处的资料）。这种情况即使内容看着相关，
   也判 false——拿北京的规则答广东的问题是错的。判定要点：
   - true=候选里有**该省自己的官方政策文件**（出处/标题指向该省），或资料明确
     列出该省归属且有官方出处；
   - false=候选只有全国通用讲解（模式对比、时间线、授课讲义这类），或主体是
     **另一个省**的地方制度。问某省时只有通用讲解**不算** true——通用规则
     答不了该省的官方口径（批次、文件、时间安排都要以该省发文为准）；
   - 问题没问具体省份时一律填 true。
   province_note 在 false 时用不超过 25 字说明（如「均为通用讲解，缺广东本省文件」）。
7. **official_gap 判缺项是否属于官方硬事实**（ADR-0100）：full 填 "none"；
   partial/no 时只在缺的是官方政策、时间节点、体检受限、退档规则、选科要求、
   专业受限、录取规则之一时填对应类别（如「体检受限」「时间节点」「官方政策」）；
   缺的只是方法/建议/整体判断则填 "none"。
8. **制度/来源隔离**（ADR-0100）：{mode_note}

【输出】只输出一个 JSON 对象，不要任何其他文字：
{{"pick":[编号, ...], "spread":{{"C":n, "P":n, "D":n, "I":n}}, "answerable":"full|partial|no", "missing":"不超过20字", "official_gap":"none|官方政策|时间节点|体检受限|退档规则|选科要求|专业受限|录取规则", "province_ok":"true|false", "province_note":"不超过25字", "reason":"不超过30字"}}"""


def _pick_llm_cfg(pick_cfg, cfg):
    """挑证模型配置：rag.pick 段优先，base_url/api_key 缺省回落 llm.fallback 同源。"""
    fb = (cfg.get("llm") or {}).get("fallback") or {}
    return {
        "base_url": (pick_cfg or {}).get("base_url") or fb.get("base_url"),
        "api_key": (pick_cfg or {}).get("api_key") or fb.get("api_key"),
        "model": (pick_cfg or {}).get("model") or "glm-4-flash",
        "timeout": (pick_cfg or {}).get("timeout") or 12,
        # 思考模型不关 thinking，700 token 会被思考吃光、挑证 JSON 半截（ADR-0043）
        "thinking": (pick_cfg or {}).get("thinking") or fb.get("thinking"),
    }


def _llm_complete(llm, messages, max_tokens, temperature, timeout):
    """挑证的模型调用薄封装（走 core.llm._complete_with）；独立成函数便于离线替身。"""
    from core.llm import _complete_with
    return _complete_with(llm, messages, max_tokens=max_tokens,
                          temperature=temperature, timeout=timeout)


def _mode_guard(picked, target_mode, answerable, ans_missing):
    """ADR-0100：full 必须由同制度、非培训证据支撑；否则降 partial 并补缺项。"""
    if not target_mode or answerable != "full":
        return answerable, ans_missing, False
    ok = False
    for it in picked or []:
        if it.get("training"):
            continue
        evm = str(it.get("system_mode") or "")
        if evm == target_mode:
            ok = True
            break
    if ok:
        return answerable, ans_missing, False
    extra = "缺同制度本地依据"
    miss = (str(ans_missing or "").strip() + "；" + extra).strip("；")[:40]
    return "partial", miss, True


def _model_pick(question, items, coverage, pick_cfg, cfg, rid, final_k, file_mode=False,
                target_mode=None):
    """把候选池交给挑证模型，返回 (条目列表或 None, 信息 dict)。

    None = 调用失败（超时/异常/JSON 失败/未配置/空 pick 无说明），由上层回退规则序。
    合法性校验（编号存在、去重、≤final_k）在这里做：不足 final_k 且 reason 含
    「不足」则接受，否则按分数补足；空 pick 且 reason 说明「不足/无关」则接受
    （上层按无资料作答），空 pick 无说明视为失败回退。
    files 模式例外（lan-share 05）：文件级范围已收敛（短名单过 LLM+核心页），
    段级模型再说「不足」多数是过严（Q5 实测：9 段候选挑 0 段，语料明明有
    分龄表）——有弹药说没有比给错弹药更危险，按分数补足不空手。
    """
    llm = _pick_llm_cfg(pick_cfg, cfg)
    if not (llm.get("base_url") and llm.get("api_key")):
        LOG.info("[%s] [rag] 挑证模型未配置（rag.pick 缺 base_url/api_key 且 llm.fallback 不可用），回退规则序", rid or "-")
        return None, {"reason": "模型未配置"}
    want = max(1, int(final_k or 8))
    missing = "、".join(m.get("value") or "" for m in (coverage or {}).get("missing") or []) or "（未标注）"
    # 政策事实题：剧本要求按「模式/计分赋分/时间门槛/专业要求/组合策略」五段作答，
    # 挑证必须给这五类留位——实测模型会默认挑 8 段概览，把「21 级档位表」这类
    # 整节硬数字当“太细”跳过，答案于是只能写「以官方公布为准」。
    policy_note = ""
    if any(w in str(question or "") for w in POLICY_WORDS):
        policy_note = (
            "【政策事实题挑证要求】本题问的是政策/制度本身，按回答需要的五类给支撑：\n"
            "①模式与科目（3+3/3+1+2、必考几门、从几门选几门、组合数）\n"
            "②计分与赋分（总分、单科分值、档位表、级差、起止分）\n"
            "③时间与门槛（合格考前提、报名与考试时间）\n"
            "④专业选科要求（物化双选、不限选考比例）\n"
            "⑤组合策略。\n"
            "带整张表或整节档位的资料（如「21 级档位表」）是硬数字来源，不要因为看起来太细而跳过；"
            "五类在候选里都有时，每类至少留 1 条，剩余名额再给最相关的内容。")
    mode_note = "本题未指定目标制度，异制度资料只作对照，通用培训资料（非官方）不能当作本地官方口径。"
    if target_mode:
        mode_note = ("本题目标制度为 %s：3+1+2 与 3+3 制度不同的资料只能作外省对照，"
                     "不得作为本地结论依据；通用培训资料（非官方）不独立支撑 full。"
                     "answerable=full 必须至少有一条同制度、非培训证据直接支撑，否则填 partial 并写缺什么。" % target_mode)
    prompt = PICK_PROMPT.format(
        question=str(question or "")[:200],
        cover=_pick_cover_note((coverage or {}).get("status")),
        missing=missing,
        policy_note=policy_note,
        lines="\n".join(_pick_lines(items)),
        final_k=want, mode_note=mode_note)
    t0 = time.time()
    try:
        text = _llm_complete(llm, [{"role": "user", "content": prompt}],
                            int(pick_cfg.get("max_tokens") or 700),
                            0 if pick_cfg.get("temperature") is None else pick_cfg.get("temperature"),
                            int(pick_cfg.get("timeout") or 12))
    except Exception as exc:
        LOG.warning("[%s] [rag] 挑证调用失败（%s: %s），回退规则序", rid or "-",
                    type(exc).__name__, str(exc)[:120])
        return None, {"reason": "调用失败"}
    obj = _extract_pick_json(text)
    if obj is None:
        LOG.warning("[%s] [rag] 挑证输出不是 JSON（%s…），回退规则序", rid or "-",
                    qclog.brief(str(text or ""), 40))
        return None, {"reason": "JSON 解析失败"}
    reason = str(obj.get("reason") or "")
    # 可答性（答案级联网触发，2026-11-25）：挑证模型看过全部候选后对「能不能
    # 回答问题」的判断，与挑几段（相关性）独立。缺字段/坏值给空串=无信号，
    # 上层（server W-01）当旧模型兼容处理，不触发联网——回归底线。
    answerable = str(obj.get("answerable") or "").strip().lower()
    if answerable not in ("full", "partial", "no"):
        answerable = ""
    ans_missing = qclog.brief(str(obj.get("missing") or "").strip(), 40)
    _og = obj.get("official_gap")
    if isinstance(_og, (list, tuple)):
        _og = "、".join(str(x) for x in _og if x)
    _og = str(_og or "").strip()
    if _og.lower() in ("none", "no", "null", "无", "没有", "不涉及", "无缺口"):
        _og = ""
    official_gap = qclog.brief(_og, 30)
    # ADR-0069：省籍判断由模型给（"true"/"false"/布尔都收）。缺字段给 None = 无信号，
    # 上层按旧口径处理（不因模型没答这个字段就阻断联网判断）。
    _pok = obj.get("province_ok")
    if isinstance(_pok, bool):
        province_ok = _pok
    elif str(_pok or "").strip().lower() in ("true", "1", "yes", "y"):
        province_ok = True
    elif str(_pok or "").strip().lower() in ("false", "0", "no", "n"):
        province_ok = False
    else:
        province_ok = None
    province_note = qclog.brief(str(obj.get("province_note") or "").strip(), 50)
    raw = obj.get("pick") if isinstance(obj.get("pick"), list) else []
    valid = {it.get("id") for it in items or []}
    picked, seen = [], set()
    for n in raw:
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if n in seen or n not in valid:
            continue
        picked.append(n)
        seen.add(n)
        if len(picked) >= want:
            break
    if not picked:
        if any(w in reason for w in _EMPTY_PICK_WORDS):
            if file_mode and items:
                # files 模式范围已收敛，段级「资料不足」视为过严：按分数补足
                # （lan-share 05 Q5：候选 9 段挑 0 段，语料有分龄表却答「无资料」）
                picked = [it["id"] for it in sorted(items, key=_pick_score, reverse=True)[:want]]
                LOG.warning("[%s] [rag] 挑证挑空但 files 模式（范围已收敛），过严兜底按分数补 %d 段",
                            rid or "-", len(picked))
                by_id = {it.get("id"): it for it in items or []}
                pv = [by_id[i] for i in picked]
                answerable, ans_missing, _dg = _mode_guard(pv, target_mode, answerable, ans_missing)
                if _dg:
                    LOG.warning("[%s] [rag] E-08 制度降级 | 目标=%s | 无同制度非培训证据，full→partial", rid or "-", target_mode)
                return pv, {
                    "reason": qclog.brief(reason, 60), "spread": _spread_of(items, picked),
                    "backfill": len(picked), "elapsed": round(time.time() - t0, 2),
                    "answerable": answerable, "ans_missing": ans_missing,
                    "official_gap": official_gap, "province_ok": province_ok,
                    "province_note": province_note, "mode_downgrade": _dg}
            LOG.info("[%s] [rag] 挑证挑空（%s），按无资料作答", rid or "-", qclog.brief(reason, 30))
            answerable, ans_missing, _dg = _mode_guard([], target_mode, answerable, ans_missing)
            return [], {"reason": qclog.brief(reason, 60), "spread": {},
                        "answerable": answerable, "ans_missing": ans_missing,
                    "official_gap": official_gap, "province_ok": province_ok,
                    "province_note": province_note, "mode_downgrade": _dg}
        LOG.warning("[%s] [rag] 挑证空 pick 且 reason 未说明（%s），回退规则序", rid or "-", qclog.brief(reason, 30))
        return None, {"reason": "空 pick 无说明"}
    backfill = 0
    if len(picked) < want and "不足" not in reason:
        rest = sorted((it for it in items or [] if it.get("id") not in seen),
                      key=_pick_score, reverse=True)
        # 只补「够格」的：低于最高分 × pad_score_ratio 的不往证据里塞。否则
        # 题型预算一放宽（政策题 12 段），低相关段会把名额填满，等于白放宽。
        top = max((_pick_score(it) for it in items or []), default=0.0)
        floor = top * float(pick_cfg.get("pad_score_ratio") or 0.6)
        rest = [it for it in rest if _pick_score(it) >= floor]
        for it in rest[:want - len(picked)]:
            picked.append(it["id"])
            seen.add(it["id"])
            backfill += 1
        if backfill:
            LOG.info("[%s] [rag] 挑证 %d 段不足且 reason 未说明「不足」，按分数补 %d 段",
                     rid or "-", len(picked) - backfill, backfill)
    by_id = {it.get("id"): it for it in items or []}
    pv = [by_id[i] for i in picked]
    answerable, ans_missing, _dg = _mode_guard(pv, target_mode, answerable, ans_missing)
    if _dg:
        LOG.warning("[%s] [rag] E-08 制度降级 | 目标=%s | 无同制度非培训证据，full→partial", rid or "-", target_mode)
    info = {"reason": qclog.brief(reason, 60), "spread": _spread_of(items, picked),
            "backfill": backfill, "elapsed": round(time.time() - t0, 2),
            "answerable": answerable, "ans_missing": ans_missing,
                    "official_gap": official_gap, "province_ok": province_ok,
            "province_note": province_note, "mode_downgrade": _dg}
    return pv, info


def _pointed_cats(question):
    """问题词表指向的类别（兜底 1 判定）：职业/干什么→D|I；政策/赋分/选科→C
    （复用 POLICY_WORDS）；方法/规划→P。按 D/I/C/P 固定序去重。"""
    q = str(question or "")
    out = []
    for cats, words in PICK_CAT_WORDS.items():
        if any(w in q for w in words):
            out.extend(cats)
    if any(w in q for w in POLICY_WORDS):
        out.append("C")
    return [c for c in ("D", "I", "C", "P") if c in out]


def _ensure_category_presence(question, picked, pool, rid, final_k):
    """兜底 1（类目不缺席，触发式）：挑证结果某类为 0 且问题词表指向该类 →
    补 1 段该类最高分，替换全局分最低的一段；不足 final_k 时改为追加不替换。
    返回 (新列表, 补位记录)。"""
    picked = list(picked or [])
    if not picked:
        return picked, []
    final_k = max(1, int(final_k or 8))
    picked_keys = {_ev_key(it) for it in picked}
    injected = set()
    fixed = []
    for cat in _pointed_cats(question):
        have = sum(1 for it in picked if str(it.get("category") or "?") == cat)
        if have:
            continue
        cands = sorted((it for it in pool or []
                        if str(it.get("category") or "?") == cat
                        and _ev_key(it) not in picked_keys),
                       key=_pick_score, reverse=True)
        if not cands:
            LOG.info("[%s] [rag] 兜底1 | 问题指向 %s 类但候选池没有该类段落，跳过", rid or "-", cat)
            continue
        add = cands[0]
        if len(picked) < final_k:
            picked.append(add)
            injected.add(len(picked) - 1)
            fixed.append({"cat": cat, "add": add.get("title"), "drop": ""})
            LOG.info("[%s] [rag] 兜底1 | %s 类为 0（问题指向），补「%s」（未满 %d 段，追加不替换）",
                     rid or "-", cat, qclog.brief(add.get("title"), 30), final_k)
        else:
            drop_idx = None
            for i in range(len(picked)):
                if i in injected:
                    continue
                if drop_idx is None or _pick_score(picked[i]) < _pick_score(picked[drop_idx]):
                    drop_idx = i
            if drop_idx is None:
                LOG.info("[%s] [rag] 兜底1 | %s 类为 0，但无不可替换段（全为兜底注入），跳过", rid or "-", cat)
                continue
            dropped = picked[drop_idx]
            picked[drop_idx] = add
            injected.add(drop_idx)
            fixed.append({"cat": cat, "add": add.get("title"), "drop": dropped.get("title")})
            LOG.info("[%s] [rag] 兜底1 | %s 类为 0（问题指向），补「%s」，替换分最低的「%s」",
                     rid or "-", cat, qclog.brief(add.get("title"), 30),
                     qclog.brief(dropped.get("title"), 30))
        picked_keys.add(_ev_key(add))
    return picked, fixed


def _pick_evidence(question, items, coverage, rag, cfg, rid, final_k, file_mode=False,
                   target_mode=None):
    """挑证主入口（R2）：模型挑证 → 合法性校验/分数补足 → 兜底 1 → 重编号。

    返回 (evidence, pick_info)：pick_info 随 coverage["pick"] 下发，含
    mode=model/rule（回退或 B 组口径时为 rule）、n、reason、spread、backfill、
    category_fallback（兜底 1 记录）、answerable/ans_missing（可答性，仅 model
    模式有——答案级联网触发用）。超时/异常/JSON 失败一律回退规则序。
    file_mode 透传给 _model_pick（files 模式挑空兜底按分数补，见其 docstring）。
    """
    pick_cfg = rag.get("pick") or {}
    items = _annotate_modes(items)
    want = max(1, int(final_k or 8))
    info = {"mode": "rule", "n": 0, "reason": "", "spread": {},
            "backfill": 0, "category_fallback": []}
    mode = str(pick_cfg.get("mode") or "model").strip().lower()
    picked = None
    if mode != "rule":
        picked, minfo = _model_pick(question, items, coverage, pick_cfg, cfg, rid, want,
                                     file_mode=file_mode, target_mode=target_mode)
        if picked is not None:
            info.update(minfo or {})
            info["mode"] = "model"
    if picked is None:
        # 回退：超时/异常/JSON 失败/未配置/空 pick 无说明 → 规则序（类目交错+分数序）；
        # mode=rule（B 组对照口径）不发起模型调用，直接规则序
        picked = _rule_pick(items, want)
        info.update({"mode": "rule", "n": len(picked),
                     "reason": "" if mode == "rule" else "规则序回退（%s）" % (info.get("reason") or "模型失败")})
    picked, category_fallback = _ensure_category_presence(question, picked, items, rid, want)
    info["category_fallback"] = category_fallback
    info["n"] = len(picked)
    evidence = []
    for i, it in enumerate(picked, start=1):
        ev = dict(it)
        ev["id"] = i
        evidence.append(ev)
    return evidence, info


# ── F2 两段式第二段：LLM 从规则短名单精挑（spec D2；两段式合并票
# .scratch/kb-file-recall/issues/05-two-stage-merge.md，用户拍板 2026-11-23）──
# 第一段=规则短名单（layers/file_catalog.py，exp/spec-file-catalog 的 22 题
# A/B 验证口径）；本段只做「短名单 ≤20 份 → LLM 挑 min_files~top_files 份」。
# LLM 失败/超时/非 JSON/不足 min_files → 发全短名单兜底（与纯规则臂同口径）——
# 两段式的下限就是第一段的短名单，不回退全范围。核心页并入去重随两路同构。


def _int_or(d, key, default):
    """配置取整数：坏值/缺值给默认。配置错不当异常炸整条检索链（回退规则兜底）。"""
    try:
        return int((d or {}).get(key) or default)
    except (TypeError, ValueError):
        return default


def _file_lines(rows):
    """短名单行：编号 | 类目 | 文件名 | 路径 | 适用范围 | 关键词（挑按行号回查）。

    keys 是目录表（tools/build_kb_files.py）的 "a|b|c" 竖线串（本仓唯一格式，
    code-review 2026-11-23 删掉了数组兼容死代码）；路径保前 2 层 40 字封顶、
    关键词前 2 个，20 行的短名单预算宽松，但行宽稳住挑证输入的可解释性。
    """
    lines = []
    for i, r in enumerate(rows or [], start=1):
        path = " > ".join(str(r.get("path") or "").split(" > ")[:2])[:40]
        klist = [k for k in str(r.get("keys") or "").split("|") if k]
        _mode = str(r.get("system_mode") or "") or "未标注"
        _scope_txt = str(r.get("display_scope") or r.get("scope") or "-")
        lines.append("%d | %s | %s | %s | %s | %s | %s" % (
            i, str(r.get("cat") or "?"), str(r.get("file") or ""),
            path, _scope_txt, _mode, "、".join(klist[:2])))
    return lines


FILE_PICK_PROMPT = """你是知识库的文件挑选员。规则引擎先筛出了一份候选文件短名单，请你从里面挑出回答家长问题必须要用的文件。

【家长问题】{question}

【类目说明】C=选科政策　P=学科规划　D=职业大典　I=集成电路
【行格式】编号 | 类目 | 文件名 | 所属路径 | 适用范围 | 制度 | 关键词

【候选短名单】
{lines}

【挑选规则】
1. 只挑与问题直接相关的文件，最多 {top_files} 份，至少 {min_files} 份。
2. 问题同时涉及政策与职业时，相关类目都要有代表。
3. 漏掉回答必需的文件比多带一份边缘相关的损失大，按需选足。
4. 只报清单里的编号，不要自造文件名。
5. 先辨问题的类型再挑：问「怎么办/纠结/怎么想/先看哪个」这类个人决策、
   方法与心态问题时，优先挑决策流程、误区对照、评估方法与自查工具类文件
   （文件名常含「第N步」「误区」「错误认知」「正确做法」「评估」「速查」
   「自评表」「清单」），不要只挑政策条文与制度对比文件——政策文件答不了
    「怎么办」；问政策规则、要求与数字时才以政策文件为主。
6. 「通用培训资料（非官方）」只能作参考，不能当作北京/某省的官方规定或本地政策依据；
   制度为 3+1+2 的资料对 3+3 地区问题只作外省对照，问本地政策时优先同制度文件。

【输出】只输出一个 JSON 对象，不要任何其他文字：
{{"files":[编号, ...], "reason":"不超过30字"}}"""


def _model_pick_files(question, rows, llm_cfg, cfg, rid, top_files, min_files):
    """短名单交给挑选模型，返回 (文件名列表或 None, 信息 dict)。

    None = 本段失败（未配置/超时/异常/非 JSON/编号全越权/不足 min_files），
    由调用方用短名单兜底（不是回退全范围）。合法性校验（编号存在、去重、
    ≤top_files）在这里做。文件级挑选没有「挑空接受」语义——挑空只是没收敛，
    规则名单兜底。模型配置经 _pick_llm_cfg 回落 llm.fallback 同源，零新密钥面。
    """
    llm = _pick_llm_cfg(llm_cfg, cfg)
    if not (llm.get("base_url") and llm.get("api_key")):
        LOG.info("[%s] [rag] 文件挑选模型未配置（rag.file_select.llm 缺 base_url/api_key 且 llm.fallback 不可用），短名单兜底", rid or "-")
        return None, {"reason": "模型未配置"}
    prompt = FILE_PICK_PROMPT.format(
        question=str(question or "")[:200],
        lines="\n".join(_file_lines(rows)),
        top_files=top_files, min_files=min_files)
    t0 = time.time()
    try:
        text = _llm_complete(llm, [{"role": "user", "content": prompt}],
                             _int_or(llm_cfg, "max_tokens", 700),
                             0 if llm_cfg.get("temperature") is None else llm_cfg.get("temperature"),
                             _int_or(llm_cfg, "timeout", 12))
    except Exception as exc:
        LOG.warning("[%s] [rag] 文件挑选调用失败（%s: %s），短名单兜底", rid or "-",
                    type(exc).__name__, str(exc)[:120])
        return None, {"reason": "调用失败"}
    obj = _extract_pick_json(text)
    if obj is None:
        LOG.warning("[%s] [rag] 文件挑选输出不是 JSON（%s…），短名单兜底", rid or "-",
                    qclog.brief(str(text or ""), 40))
        return None, {"reason": "JSON 解析失败"}
    reason = str(obj.get("reason") or "")
    raw = obj.get("files") if isinstance(obj.get("files"), list) else []
    picked, seen = [], set()
    for n in raw:
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if n in seen or n < 1 or n > len(rows):
            continue
        picked.append(n)
        seen.add(n)
        if len(picked) >= top_files:
            break
    if len(picked) < min_files:
        LOG.warning("[%s] [rag] 文件挑选 %d 份不足 min_files=%d（reason=%s），短名单兜底",
                    rid or "-", len(picked), min_files, qclog.brief(reason, 30))
        return None, {"reason": "挑选 %d 份不足 min_files=%d" % (len(picked), min_files),
                      "picked": len(picked), "model_reason": qclog.brief(reason, 60)}
    files = [str(rows[n - 1].get("file") or "") for n in picked]
    return files, {"reason": qclog.brief(reason, 60),
                   "elapsed": round(time.time() - t0, 2)}


def _pick_files_llm(question, agent, short_files, rag, cfg, rid):
    """两段式第二段主入口：短名单 → LLM 精挑 → 核心页并入。

    返回 (files, info)：files 恒非空——LLM 成功用精挑结果，失败发全短名单兜底
    （2026-11-23 三臂 v3 口径：与纯规则臂同份量，截前 10 会丢后半段弹药），
    核心页并入去重随两路同构。
    rag.file_select.llm.enabled 关 → 返回 (None, {"llm_mode": "off"})，调用方
    直接用短名单（纯规则模式，与 exp/spec-file-catalog 的验证行为一致）。
    """
    fs = rag.get("file_select") or {}
    llm_cfg = fs.get("llm") or {}
    if not llm_cfg.get("enabled"):
        return None, {"llm_mode": "off"}
    # 桥接 _norm_file_names 上限 60：top_files 超过会被静默截断，先夹在应用侧
    top_files = max(1, min(_int_or(llm_cfg, "top_files", 10), 60))
    # min_files 缺省 6（2026-11-23 三臂 v2 复跑实证收回 3：LLM 老实挑 3—5 份窄名单
    # 反而伤段级覆盖——final 19→17、Top3 19→15；6 的下限是覆盖保护，白调可接受）
    min_files = max(1, min(_int_or(llm_cfg, "min_files", 6), top_files))
    from layers.file_catalog import load_catalog
    by_file = {str(r.get("file") or ""): r
               for r in load_catalog(fs.get("catalog"))}
    rows = [by_file[f] for f in short_files if f in by_file]
    files, info = _model_pick_files(question, rows, llm_cfg, cfg, rid,
                                    top_files, min_files)
    if files:
        llm_mode, picked = "model", len(files)
    else:
        # 规则兜底发全短名单（2026-11-23 修正，不截 top_files）：三臂实测题 4
        # 「2027 补报」的期望文件排 11—20 名，截前 10 会把后半段弹药扔掉——
        # 兜底口径必须与纯规则臂（发全名单）对齐，输赢才只在 LLM 段本身
        files = list(short_files)
        llm_mode, picked = "fallback", len(files)
    # 核心页并入去重：桥接 files 模式禁了核心页补位（收到 files 即置
    # core_files=None），应用侧不并入就丢总览页；core_boost 关时不强塞
    core_added = 0
    if rag.get("core_boost", True):
        for core in core_pages(agent):
            if core not in files:
                files.append(core)
                core_added += 1
    info = dict(info or {}, llm_mode=llm_mode, rule_n=len(short_files),
                picked=picked, n=len(files), files=list(files),
                core_added=core_added)
    LOG.info("[%s] [rag] 两段式第二段 | 短名单=%d 份 | LLM=%s 选 %d 份 | 核心页并入 %d = 下发 %d 份 | reason=%s | elapsed=%s",
             rid or "-", len(short_files), llm_mode, picked, core_added, len(files),
             info.get("reason") or "-", info.get("elapsed"))
    return files, info


# ── R3 摘要区（v9 §6）──────────────────────────────────────────────
# 只挑证路径产生（见 rag_search）：全量区 8 段正文可引用 [n]，摘要区给
# 「库内相关但未展开」的资料线索，让模型能说「资料里另有《X》一节」却不能
# 把线索当依据展开。开关 rag.evidence.digest_k（0=关，缺省）。

# 线索标签的裁剪上限（非配置项）：真实库文件名约 25—35 字（04-030_1.2与3+1+2
# 省份的硬对比（避免用错攻略）.md 这种），超长名裁尾保前缀（编号在前，识别性
# 不丢），把摘要区单行预算摁在「标签 30 + 首 digest_clip 字」≈70 字内
_DIGEST_LABEL_CLIP = 30


def _digest_label(it):
    """线索标签：文件名（或章节标题），30 字封顶。"""
    label = str(it.get("file_name") or it.get("section_title") or it.get("title") or "")
    return label[:_DIGEST_LABEL_CLIP]


def _build_digest(pool, evidence, rag):
    """摘要区数据（R3）：池中未挑中的条目按分数取 top digest_k。

    挑中的段进全量区可引用，不重复出现；条目只带 title/head 两个字段，渲染层
    零解析。挑空（evidence 空）时按无资料作答，摘要区与「无资料」硬约束矛盾，
    不产生。digest_k<=0/缺 rag.evidence 返回空列表，调用方据此不带
    coverage["digest"] 键——渲染层零输出，与 C 组行为逐键一致。
    """
    ev_cfg = rag.get("evidence") or {}
    try:
        k = int(ev_cfg.get("digest_k") or 0)
    except (TypeError, ValueError):
        k = 0
    if k <= 0 or not pool or not evidence:
        return []
    try:
        clip = max(1, int(ev_cfg.get("digest_clip") or 40))
    except (TypeError, ValueError):
        clip = 40
    picked = {_ev_key(it) for it in evidence or []}
    rest = [it for it in pool if _ev_key(it) not in picked]
    rest.sort(key=_pick_score, reverse=True)
    out = []
    for it in rest[:k]:
        head = re.sub(r"\s+", " ", str(it.get("content") or ""))[:clip]
        out.append({"title": _digest_label(it), "head": head})
    return out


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
    """免责分级（ADR-0058）：只有问题里出现政策类字眼才算政策题。

    原来多一条「路由到 admission 官一律算政策」——升学规划官接的很多题其实是
    选专业/选方向的经验问题，没有政策字眼也套上「政策具有时效性」的免责与
    标号要求，编号和「政策原文」清单跟着泛化。用户拍板：用户在问题里出现
    政策的字眼才算，否则一律不认为是问政策。agent 参数保留（签名兼容）。
    """
    if any(w in question for w in ["多动症", "自闭", "抑郁", "焦虑", "诊断", "吃药", "抽动", "智力"]):
        return "MEDICAL"
    if any(w in question for w in POLICY_WORDS):
        return "POLICY"
    return "GENERAL"


DISCLAIMER_TEXT = {
    "MEDICAL": "以上内容不构成任何诊断或医疗建议。是否需要评估必须由医生判断，请前往正规医院儿童心理科或儿童保健科就诊。",
    "POLICY": "政策具有时效性与区域差异，具体以当年当地教育行政部门发布的正式文件为准。",
    "GENERAL": "以上为通用建议，不构成决策依据，请结合孩子实际情况调整。",
}
