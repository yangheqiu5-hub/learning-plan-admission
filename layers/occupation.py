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


# 职业编码：4-04-05-01（职业）/ 4-04-05（小类）/ 4-04（中类）。回答里印了编码，家长会拿它回查。
_CODE_RE = re.compile(r"\d-\d\d(?:-\d\d)*(?:-\d\d)?")


def _hit(rec, level, reason, qlen, alias_idx=None):
    """排序键 = 匹配级别 > 别名表顺序 > 分层 > 名称长度。

    level 越小越可信（0 编码 / 1 精确名 / 2 别名精确 …）。别名表里 codes[0] 是主叫法，
    同级别下 alias_idx 小的先出。

    ``LAYER_RANK`` 曾经是**第一**排序键，于是 core 级的弱命中压过 support 级的精确命中，
    再被 limit=3 截断：「电工」的精确名 6-31-01-03 排到第 8 位、家长拿到的是「发电/变电/
    输电工程技术人员」；「焊工」的喷涂喷焊工（名称包含）排在「焊工」（精确名）前面。
    分层只做「露给家长的推荐范围」的 tie-break（ADR-0022 决策 5：layer 不管可查性）。
    """
    return {"rec": rec, "level": level, "reason": reason,
            "rank": (-level,
                     -(alias_idx if alias_idx is not None else 0),
                     LAYER_RANK.get(rec.get("layer"), 0),
                     -abs(len(rec.get("name", "")) - qlen))}


def lookup(question, limit=3):
    """九级匹配，返回 [{rec, level, reason, rank}]，

    已按 匹配级别 → 别名顺序 → 分层 → 名称长度 排序。
    """
    st = load()
    q = normalize(question)
    if not q or len(q) < 2 or not st["jobs"]:
        return []
    out, seen = [], set()

    def add(rec, level, reason, alias_idx=None):
        if not rec or rec.get("code") in seen:
            return
        seen.add(rec.get("code"))
        out.append(_hit(rec, level, reason, len(q), alias_idx))

    # 0 编码（全码 → 该职业；前缀 → 该小类/中类下的全部职业，按编码顺序列举）
    m = _CODE_RE.search(q)
    if m:
        code = m.group(0)
        add(st["by_code"].get(code), 0, "职业编码精确命中「%s」" % code)
        pre = sorted((r for r in st["jobs"]
                      if r.get("code") != code and (r.get("code") or "").startswith(code)),
                     key=lambda r: r.get("code") or "")
        for idx, rec in enumerate(pre):
            add(rec, 0, "职业编码前缀命中「%s」" % code, idx)
    # 1 精确名
    if q in st["by_name"]:
        add(st["by_name"][q], 1, "职业名精确命中")
    # 2 别名精确（含"程序员""产品经理"这类市场叫法），codes[0] 为主叫法
    for idx, c in enumerate(st["alias"].get(q, [])):
        add(st["by_code"].get(c), 2, "别名命中「%s」" % q, idx)
    # 3 别名/名称包含查询词（把「半导体芯片」这类半截词接上）
    if len(q) >= 2:
        for w, codes in st["alias"].items():
            if w == q:
                continue
            if q in w or (len(w) >= 2 and w in q):
                for idx, c in enumerate(codes[:2]):
                    add(st["by_code"].get(c), 3, "别名模糊「%s」" % w, idx)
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
    if len(q) >= 2:
        bare = _strip_suffix(q)
        if bare != q:
            for rec in st["jobs"]:
                if bare in rec.get("name", "") or _strip_suffix(rec.get("name", "")) == bare:
                    add(rec, 6, "去后缀后匹配「%s」" % bare)
    # 7 工种名（「外延工」这类，藏在本职业包含的工种里）
    if len(q) >= 2:
        for rec in st["jobs"]:
            for g in rec.get("gongzhong") or []:
                if q == g or (len(q) >= 3 and q in g):
                    add(rec, 7, "工种名「%s」" % g)
                    break
    # 8 中类/小类名（「数字技术」这种，落到该小类的代表职业）
    if len(q) >= 3:
        for rec in st["jobs"]:
            if q in (rec.get("zhong_name") or "") or q in (rec.get("xiao_name") or ""):
                add(rec, 8, "分类名命中「%s」" % q)
    # 各级全部跑完再排序：以前各级用 `if not out` 短路，弱命中会挡住强命中
    # （「电工」的精确名被 5 条「发电/变电/输电工程技术人员」挡住就是这条引起的）。
    # 两遍稳定排序：先按编码定序，再按 rank 倒排，同 rank 的保持编码升序。
    out.sort(key=lambda h: h["rec"].get("code") or "")
    out.sort(key=lambda h: h["rank"], reverse=True)
    return out[:limit]


def get(code):
    load()
    return STATE["by_code"].get(str(code or ""))


def fmt_content(rec):
    lines = ["定义：%s" % (rec.get("definition") or "（大典未给定义）")]
    tasks = rec.get("tasks") or []
    if tasks:
        # 全量给，不截断。以前只给前 8 条，厨师那张有 11 条的任务表被砍成 8 条，
        # 模型再砍到 5 条还照样写「照抄大典原文」——家长以为这就是全部。
        # 大典最长 16 条，全给也只多几百字，比丢掉条目强。
        lines.append("主要工作任务（共 %d 条，以下为全部）：" % len(tasks))
        lines.extend(tasks)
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


def _one_line(rec, n=60):
    s = (rec.get("definition") or "").strip()
    s = s.split("。")[0]
    return s[:n] + ("…" if len(s) > n else "") if s else "（大典未给定义）"


def related_evidence(code, max_xiao=12):
    """相近职业候选集：同一个说法还会指到的职业 + 同小类兄弟 + 同中类的小类名。

    为什么由代码给、不让模型自己挑：「程序员」那次模型从 1636 条里挑了 4-04-04-01
    信息通信网络运行管理员，而真正该并列比较的 2-02-10-03 一直在证据里却没被用。
    候选集只剩这三段，“相近职业”就无处自由发挥。
    """
    rec = get(code)
    if not rec:
        return None
    st = load()
    xiao, zhong = rec.get("xiao"), rec.get("zhong")
    # 一段：别名表里和本职业同处一个叫法的其他职业（codes[0] 之外的备选）
    sib, words = [], []
    for w, codes in st["alias"].items():
        if code in codes:
            words.append(w)
            for c in codes:
                if c != code and c not in sib:
                    sib.append(c)
    # 二段：同一小类下的全部兄弟职业
    mates = [r for r in st["jobs"] if r.get("xiao") == xiao and r.get("code") != code]
    mates.sort(key=lambda r: (-LAYER_RANK.get(r.get("layer"), 0), r.get("code") or ""))
    # 三段：同中类还有哪些小类（告诉模型“这个方向还有哪些分支”，不展开职业）
    xs, seen_x = [], set()
    for r in st["jobs"]:
        if r.get("zhong") == zhong and r.get("xiao") != xiao and r.get("xiao") not in seen_x:
            seen_x.add(r.get("xiao"))
            xs.append((r.get("xiao"), r.get("xiao_name")))
    xs.sort()

    lines = ["主职业：%s %s｜%s %s" % (code, rec.get("name"), xiao, rec.get("xiao_name"))]
    if sib:
        lines.append("")
        lines.append("一、同一个说法（%s）在大典里还会指到这些职业：" % "、".join("「%s」" % w for w in words))
        for c in sib:
            r = st["by_code"].get(c) or {}
            lines.append("- %s %s［%s］：%s" % (c, r.get("name"), LAYER_NAME.get(r.get("layer"), ""), _one_line(r)))
    lines.append("")
    lines.append("二、同一小类（%s %s）下的其他职业，共 %d 个：" % (xiao, rec.get("xiao_name"), min(len(mates), max_xiao)))
    for r in mates[:max_xiao]:
        lines.append("- %s %s［%s］：%s" % (r.get("code"), r.get("name"),
                                         LAYER_NAME.get(r.get("layer"), ""), _one_line(r)))
    if xs:
        lines.append("")
        lines.append("三、同中类（%s %s）下还有这些小类：" % (zhong, rec.get("zhong_name")))
        lines.append("、".join("%s %s" % (x, xn) for x, xn in xs[:12]))
    lines.append("")
    lines.append("约束：谈“相近的职业”时只能从上列候选里选，只讲大典原文的任务差异；"
                 "不判定孩子适合哪个，不比较就业率与薪资。")
    return {
        "id": 0,
        "title": "与「%s」容易混的职业候选集" % rec.get("name"),
        "content": "\n".join(lines),
        "score": None,
        "chunk_id": "occ-related:%s" % code,
        "file_name": "职业大典（2022年版）",
        "section_title": "%s %s 及其同小类职业" % (xiao, rec.get("xiao_name")),
        "source": "occupation-related",
        "org": "国家职业分类大典修订工作委员会",
        "doc_no": "职业编码 %s" % code,
        "publish_date": "2022",
        "credibility": "官方（社会公示稿）",
        "links": [],
        "year": 2022,
        "match_reason": "同叫法备选 + 同小类兄弟",
        "layer": rec.get("layer"),
    }


def _map_for(rec):
    """专业映射：小类优先，中类兜底。major_map 的 xiao/zhong 两个命名空间。"""
    st = load()
    mp = st.get("majors") or {}
    return ((mp.get("xiao") or {}).get(rec.get("xiao"))
            or (mp.get("zhong") or {}).get(rec.get("zhong")) or {})


def major_of(code):
    """职业代码 → 专业映射（小类优先、中类兜底）。返回 (专业类列表, 选科)。

    给报告院校板块用：家长说的是职业（想当医生）时，经职业 → 专业类 → 一级学科
    落到院校卡（ADR-0079 缺口②）。查不到返回空，调用方必须明说列不出、不许猜。
    """
    st = load()
    rec = (st.get("by_code") or {}).get(str(code or ""))
    if not rec:
        return [], ""
    mp = _map_for(rec)
    return list(mp.get("majors") or []), mp.get("selection") or ""


def clusters():
    load()
    return STATE["clusters"] or {}


def cluster_meta(cluster_id):
    """集群的口径说明（name/intro/note）。note 写的是对应本科/高职专业门类，
    用来说明「这个方向按什么归的」，避免把中类名直接外露引起误读（2026-12-13）。"""
    c = (clusters() or {}).get(cluster_id) or {}
    return {"id": cluster_id, "name": c.get("name") or "",
            "intro": c.get("intro") or "", "note": c.get("note") or ""}


def cards(cluster_id=None, limit=12, layer=None):
    """职业卡（阶段五用）。默认只出 core/support，special 需显式 layer 或全量查询。

    例外：整组都是工艺/技能岗的集群（manufacture 制造与技能，大典第六大类全是 special）
    core/support 里一张卡都没有，此时默认口径回退到 special——否则「制造与技能」
    点了是空列表（2026-12-13 改小类粒度时发现）。"""
    load()
    ids = None
    if cluster_id and STATE["clusters"]:
        c = STATE["clusters"].get(cluster_id) or {}
        zhong = set(c.get("zhong") or [])
        ids = zhong or None
    if ids is not None and not layer:
        # 该集群在 core/support 里没有任何职业 → 回退 special（见 docstring 例外）
        if not any(r.get("layer") != "special" and (r.get("zhong") in ids or r.get("xiao") in ids)
                   for r in STATE["jobs"]):
            layer = "special"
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
            # ADR-0078：卡片头部优先显示小类名（「数学/物理/化学研究人员」），
            # 中类名「科学研究人员」太笼统，家长看不出这职业到底研究什么。
            "xiao_name": rec.get("xiao_name"),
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
