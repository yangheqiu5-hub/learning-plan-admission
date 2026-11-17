# -*- coding: utf-8 -*-
"""职业字典 · 确定性查询层。

数据来自《中华人民共和国职业分类大典（2022 年版）》（社会公示稿，1636 个职业），
由 D:/项目/261026/12_高考选科/知识库/_build/extract_dadian.py 抽取，
tools/sync_occupation.py 同步到 data/occupation/。本模块只读，不写数据。

设计取舍：
  * **绕开向量检索**。职业问题问的是「这个职业是什么」，是精确事实，不是语义相似；
    走本地内存匹配，毫秒级，且不受桥接 degraded / 配额 / 覆盖判定影响。
  * **别名表是必需品**。大典用的是官方职业名，家长说的是市场叫法（实测「程序员」
    「产品经理」「算法」在大典名称里 0 命中），所以匹配顺序是 别名 → 名称 → 模糊。
  * **分层不隐藏**。layer=core（第二大类 489 个专业技术人员）优先排序、优先上卡片，
    但 special（制造/军队等）照样查得到——集成电路那 15 篇就引用了 6-25 制造类职业。
"""
import io
import json
import os
import re
import threading

_HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.environ.get("OCC_DIR") or os.path.join(os.path.dirname(_HERE), "data", "occupation")

F_JOBS = "职业大典.jsonl"
F_ALIAS = "别名表.json"
F_CLUSTER = "集群.json"
F_MAJOR = "major_map.json"

LAYER_RANK = {"core": 3, "support": 2, "special": 1}
LAYER_NAME = {"core": "主推", "support": "常见", "special": "冷门/产业类"}

# 去口语壳：家长不会按词典提问
_LEAD = ("我想知道", "我想问", "想问一下", "请问", "我想当", "我想做", "以后想当", "将来想当",
         "以后做", "将来做", "想成为", "成为", "当", "做", "什么是", "啥是", "了解一下", "介绍一下")
_TAIL = ("是干什么的", "干什么的", "是做什么的", "做什么的", "是干嘛的", "干嘛的", "干什么", "做什么",
         "这个职业", "这个专业", "这个工作", "怎么样", "好不好", "前景怎么样", "前景如何", "前景",
         "是什么", "是什么意思", "的意思", "是啥", "吗", "呢", "啊", "呀", "？", "?", "。", ".", "！", "!",
         "的", "工作", "职业")

STATE = {"mtime": None, "jobs": [], "by_code": {}, "by_name": {}, "alias": {},
         "clusters": {}, "majors": {}, "loaded_at": "", "error": ""}
LOCK = threading.RLock()


def _stat_key():
    parts = []
    for n in (F_JOBS, F_ALIAS, F_CLUSTER, F_MAJOR):
        p = os.path.join(DIR, n)
        try:
            parts.append("%s:%d" % (n, os.path.getmtime(p)))
        except OSError:
            parts.append("%s:-" % n)
    return "|".join(parts)


def _read_json(name):
    p = os.path.join(DIR, name)
    if not os.path.exists(p):
        return {}
    try:
        with io.open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def load(force=False):
    """按文件 mtime 热重载（与 kb_scope 同一套路，改数据不用重启）。"""
    with LOCK:
        key = _stat_key()
        if not force and key == STATE["mtime"]:
            return STATE
        STATE["mtime"] = key
        jobs, by_code, by_name = [], {}, {}
        p = os.path.join(DIR, F_JOBS)
        if os.path.exists(p):
            with io.open(p, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    jobs.append(rec)
                    by_code[rec.get("code", "")] = rec
                    by_name[rec.get("name", "")] = rec
        decl = _read_json(F_ALIAS)
        alias = {k: v for k, v in (decl.get("aliases") or {}).items() if v}
        STATE.update(jobs=jobs, by_code=by_code, by_name=by_name, alias=alias,
                     clusters=(_read_json(F_CLUSTER) or {}).get("clusters") or {},
                     majors=_read_json(F_MAJOR) or {},
                     error="" if jobs else "职业字典为空（先跑 tools/sync_occupation.py）")
        return STATE


def normalize(q):
    s = re.sub(r"\s+", "", str(q or ""))
    changed = True
    while changed:
        changed = False
        for w in _LEAD:
            if s.startswith(w) and len(s) > len(w):
                s, changed = s[len(w):], True
        for w in _TAIL:
            if s.endswith(w) and len(s) > len(w):
                s, changed = s[: -len(w)], True
    return s


def _strip_suffix(name):
    for suf in ("专业技术人员", "工程技术人员", "技术人员", "专业人员", "人员", "工程师", "技师", "师", "工", "员"):
        if name.endswith(suf) and len(name) > len(suf) + 1:
            return name[: -len(suf)]
    return name


def _hit(rec, level, reason, qlen):
    return {"rec": rec, "level": level, "reason": reason,
            "rank": (LAYER_RANK.get(rec.get("layer"), 0), level, -abs(len(rec.get("name", "")) - qlen))}


def lookup(question, limit=3):
    """七级匹配，返回 [{rec, level, reason, rank}]，已按 分层 → 匹配级别 → 名称长度 排序。"""
    st = load()
    q = normalize(question)
    if not q or len(q) < 2 or not st["jobs"]:
        return []
    out, seen = [], set()

    def add(rec, level, reason):
        if not rec or rec.get("code") in seen:
            return
        seen.add(rec.get("code"))
        out.append(_hit(rec, level, reason, len(q)))

    # 1 精确名
    if q in st["by_name"]:
        add(st["by_name"][q], 1, "职业名精确命中")
    # 2 别名精确（含"程序员""产品经理"这类市场叫法）
    for c in st["alias"].get(q, []):
        add(st["by_code"].get(c), 2, "别名命中「%s」" % q)
    # 3 别名/名称包含查询词（把「半导体芯片」这类半截词接上）
    if not out and len(q) >= 2:
        for w, codes in st["alias"].items():
            if q in w or (len(w) >= 2 and w in q):
                for c in codes[:2]:
                    add(st["by_code"].get(c), 3, "别名模糊「%s」" % w)
    # 4 职业名包含查询词
    if len(q) >= 2:
        for rec in st["jobs"]:
            if q in rec.get("name", ""):
                add(rec, 4, "职业名包含「%s」" % q)
    # 5 查询词包含职业名（「我想当计算机程序设计员」剥壳后仍带修饰）
    if len(q) >= 3:
        for rec in st["jobs"]:
            n = rec.get("name", "")
            if len(n) >= 3 and n in q:
                add(rec, 5, "查询包含职业名「%s」" % n)
    # 6 去后缀模糊（数据分析师 ↔ 商务数据分析师）
    if not out and len(q) >= 2:
        bare = _strip_suffix(q)
        if bare != q:
            for rec in st["jobs"]:
                if bare in rec.get("name", "") or _strip_suffix(rec.get("name", "")) == bare:
                    add(rec, 6, "去后缀后匹配「%s」" % bare)
    # 7 工种名（「外延工」这类，藏在本职业包含的工种里）
    if not out and len(q) >= 2:
        for rec in st["jobs"]:
            for g in rec.get("gongzhong") or []:
                if q == g or (len(q) >= 3 and q in g):
                    add(rec, 7, "工种名「%s」" % g)
                    break
    # 8 中类/小类名（「数字技术」这种，落到该小类的代表职业）
    if not out and len(q) >= 3:
        for rec in st["jobs"]:
            if q in (rec.get("zhong_name") or "") or q in (rec.get("xiao_name") or ""):
                add(rec, 8, "分类名命中「%s」" % q)
                if len(out) >= limit:
                    break
    out.sort(key=lambda h: h["rank"], reverse=True)
    return out[:limit]


def get(code):
    load()
    return STATE["by_code"].get(str(code or ""))


def fmt_content(rec):
    lines = ["定义：%s" % (rec.get("definition") or "（大典未给定义）")]
    tasks = rec.get("tasks") or []
    if tasks:
        lines.append("主要工作任务：")
        lines.extend(tasks[:8])
    gz = rec.get("gongzhong") or []
    if gz:
        lines.append("本职业包含但不限于下列工种：%s" % "、".join(gz[:12]))
    mark = {"S": "S（数字职业）", "L": "L（绿色职业）", "L/S": "L/S（数字 + 绿色职业）"}.get(
        rec.get("mark") or "", "无")
    lines.append("所属：第%s大类 %s → %s %s → %s %s；标识：%s；出处：《中华人民共和国职业分类大典（2022 年版）》第 %s 页"
                 % (rec.get("big"), rec.get("big_name"), rec.get("zhong"), rec.get("zhong_name"),
                    rec.get("xiao"), rec.get("xiao_name"), mark, rec.get("printed_page")))
    return "\n".join(lines)


def to_evidence(hits, start_id=1):
    """转成 prompt.py 认的证据结构。score=None 是刻意的：不做分数排序，原样进 final_k。"""
    ev = []
    for i, h in enumerate(hits):
        rec = h["rec"]
        ev.append({
            "id": start_id + i,
            "title": "%s %s" % (rec.get("code"), rec.get("name")),
            "content": fmt_content(rec),
            "score": None,
            "chunk_id": "occ:%s" % rec.get("code"),
            "file_name": "职业大典（2022年版）",
            "section_title": "第%s大类 %s" % (rec.get("big"), rec.get("big_name")),
            "source": "occupation",
            "org": "国家职业分类大典修订工作委员会",
            "doc_no": "职业编码 %s" % rec.get("code"),
            "publish_date": "2022",
            "credibility": "官方（社会公示稿）",
            "links": [],
            "year": 2022,
            "match_reason": h["reason"],
            "layer": rec.get("layer"),
        })
    return ev


def _map_for(rec):
    """专业映射：小类优先，中类兜底。major_map 的 xiao/zhong 两个命名空间。"""
    st = load()
    mp = st.get("majors") or {}
    return ((mp.get("xiao") or {}).get(rec.get("xiao"))
            or (mp.get("zhong") or {}).get(rec.get("zhong")) or {})


def clusters():
    load()
    return STATE["clusters"] or {}


def cards(cluster_id=None, limit=12, layer=None):
    """职业卡（阶段五用）。默认只出 core/support，special 需显式 layer 或全量查询。"""
    load()
    ids = None
    if cluster_id and STATE["clusters"]:
        c = STATE["clusters"].get(cluster_id) or {}
        zhong = set(c.get("zhong") or [])
        ids = zhong or None
    out = []
    for rec in STATE["jobs"]:
        # 集群里可以写中类（2-02）也可以写小类（2-02-38），两边都认
        if ids is not None and rec.get("zhong") not in ids and rec.get("xiao") not in ids:
            continue
        lay = rec.get("layer")
        if layer:
            if lay != layer:
                continue
        elif lay == "special":
            continue
        mp = _map_for(rec)
        majors = mp.get("majors") or []
        sel = mp.get("selection") or ""
        out.append({
            "code": rec.get("code"), "name": rec.get("name"), "mark": rec.get("mark"),
            "layer": lay, "big_name": rec.get("big_name"), "zhong_name": rec.get("zhong_name"),
            "one_line": (rec.get("definition") or "").split("。")[0] + "。",
            "tasks": (rec.get("tasks") or [])[:3],
            "majors": majors, "selection": sel, "page": rec.get("printed_page"),
        })
        if len(out) >= limit:
            break
    return out


def selection_chain(code):
    """职业 → 专业类 → 选科要求。映射未覆盖时返回 ok=False，调用方不得猜。"""
    rec = get(code)
    if not rec:
        return {"ok": False, "reason": "no_job"}
    mp = _map_for(rec)
    if not mp.get("majors"):
        return {"ok": False, "reason": "no_mapping", "job": rec,
                "message": "这个职业所属的「%s」还没有可靠的专业对应关系。" % rec.get("zhong_name")}
    return {"ok": True, "job": rec, "majors": mp.get("majors"),
            "selection": mp.get("selection") or "",
            "basis": mp.get("basis") or ""}


CHAIN_CUES = ("选科", "选什么", "报什么专业", "对口专业", "专业方向", "学什么专业", "能报什么", "对应什么专业")


def wants_chain(question):
    return any(c in str(question or "") for c in CHAIN_CUES)


def chain_evidence(code):
    """把「职业 → 专业类 → 选科要求」压成一条证据。未映射时返回 None，由调用方收口。"""
    ch = selection_chain(code)
    if not ch.get("ok"):
        return None, ch
    j = ch["job"]
    content = "\n".join([
        "职业：%s %s（%s）" % (j.get("code"), j.get("name"), j.get("zhong_name")),
        "对应大学专业类：%s" % "、".join(ch["majors"]),
        "选科要求：%s" % (ch.get("selection") or "以当年本省官方公布为准"),
        "说明：%s" % (ch.get("basis") or ""),
        "提醒：具体到院校专业组的要求每年可能调整，以当年《招生专业目录》为准。",
    ])
    ev = {
        "id": 0, "title": "%s 对应的专业与选科要求" % j.get("name"),
        "content": content, "score": None,
        "chunk_id": "occ-map:%s" % code, "file_name": "职业字典·专业映射",
        "section_title": "职业 → 专业 → 选科",
        "source": "occupation-map",
        "org": "整理自《职业分类大典（2022 年版）》与教育部本科专业目录",
        "doc_no": "依据 选科/06-083、06-088、06-081",
        "publish_date": "2026", "credibility": "整理（选科要求为概括口径）",
        "links": [], "year": 2026,
    }
    return ev, ch


def status():
    st = load()
    return {"dir": DIR, "jobs": len(st["jobs"]), "aliases": len(st["alias"]),
            "clusters": len(st["clusters"]),
            "majors": len((st["majors"] or {}).get("xiao") or {}) + len((st["majors"] or {}).get("zhong") or {}),
            "layers": {}, "error": st["error"]} if not st["jobs"] else {
        "dir": DIR, "jobs": len(st["jobs"]), "aliases": len(st["alias"]),
        "clusters": len(st["clusters"]),
        "majors": len((st["majors"] or {}).get("xiao") or {}) + len((st["majors"] or {}).get("zhong") or {}),
        "error": st["error"]}
