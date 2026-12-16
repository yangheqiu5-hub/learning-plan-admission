# -*- coding: utf-8 -*-
"""录取数据查询：「我这个分数能上哪些大学」——按**位次**比对官方投档线（ADR-0080）。

为什么按位次而不是分数：投档线每年随试题难度浮动，同分不同年位次差很大；位次跨年可比。
分数只用于显示（家长看得懂），匹配一律走 一分一段 → 位次。

数据：data/admission/<province>/<year>.json（fetch_admission.py 生成），不进检索语料。

对外（报告与回答共用）：
    load(province, year=None)                  → doc 或 None（省份/年份没数据）
    rank_for_score(doc, score)                 → 累计位次（该分数的全市位次上限）
    score_for_rank(doc, rank)                  → 位次大致对应的分数
    requirements_ok(require, subjects)         → True/False/None（None=选科未知，需家长核对）
    pick(doc, score, subjects=(), per_bucket=6) → {"user_rank", "buckets": {"冲","稳","保"}}
    format_pick(res, doc)                      → Markdown 表

口径：投档线是「院校专业组最低投档总分」，不是专业录取线；同分再比语文/数学/外语。
"""

import json
import os
import re

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMISSION_ROOT = os.path.join(HERE, "data", "admission")

# 已收录的省份（中文名 → 数据目录名）；报告里按档案省份落地
PROVINCE_DIR = {"北京": "beijing", "上海": "shanghai", "江苏": "jiangsu", "浙江": "zhejiang",
                "山东": "shandong"}

_CN_SUBJECT = {"物理": "物理", "化学": "化学", "生物": "生物", "历史": "历史",
               "政治": "思想政治", "思想政治": "思想政治", "地理": "地理"}
_SUBJECT_ALIAS = {"物": "物理", "化": "化学", "生": "生物", "史": "历史", "政": "思想政治",
                  "地": "地理"}

_CACHE = {}


def covered_provinces():
    """已收录录取数据的省份（中文名，顿号连接）；外省题靠这句话明说没有数据。"""
    return "、".join(PROVINCE_DIR)


def _norm_prov(prov):
    """省份名归一化：档案里写「北京市」「上海市」，数据目录是「北京」「上海」。"""
    t = str(prov or "").strip()
    for suf in ("特别行政区", "自治区", "省", "市"):
        if t.endswith(suf) and len(t) > len(suf):
            t = t[: -len(suf)]
            break
    return t

# 冲稳保按位次比 r = 专业组位次 / 我的位次：r<1 表示专业组录取位次更靠前（更难）。
# 2026-12-15 用 2025→2026 北京数据回测校准（qc_admission_backtest.py）：按展示口径
# （同校去重 + 每档取最贴近 6 条）实测录取命中率 冲 66% / 稳 76% / 保 94%，与标签
# 语义相符，阈值不再动。「保」不设上界：高分家长在 [1.12, 1.35) 里常常一条都没有
# （680 分实测保档全空），而他们真正能保底的院校专业组就在更靠后的位置——按贴近度
# 排序后取前 6 个即可，硬截断反而让保档消失。
_BUCKETS = (("冲", 0.75, 0.98), ("稳", 0.98, 1.12), ("保", 1.12, None))


def _years(province):
    d = os.path.join(ADMISSION_ROOT, PROVINCE_DIR.get(province, province))
    if not os.path.isdir(d):
        return []
    return sorted(int(fn[:4]) for fn in os.listdir(d) if re.fullmatch(r"\d{4}\.json", fn))


def load(province="北京", year=None):
    """读某省某年的录取数据；year 缺省取最新一年。无数据返回 None（调用方明说没有）。"""
    prov = _norm_prov(province)
    pdir = PROVINCE_DIR.get(prov, prov)
    if year is None:
        ys = _years(prov)
        if not ys:
            return None
        year = ys[-1]
    path = os.path.join(ADMISSION_ROOT, pdir, "%s.json" % year)
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    key = (path, mt)
    if key not in _CACHE:
        with open(path, "r", encoding="utf-8") as f:
            _CACHE.clear()
            _CACHE[key] = json.load(f)
    return _CACHE[key]


def rank_for_score(doc, score):
    """分数 → 累计位次（该分数段的全市位次上限）。表外低分用末行累计。"""
    try:
        s = int(score)
    except (TypeError, ValueError):
        return None
    rows = (doc or {}).get("score_rank") or []
    if not rows:
        return None
    first = rows[0]
    if first.get("gt") and s >= first["score"]:
        return first["cum"]
    best = None
    for r in rows:
        if r.get("gt") or r["score"] > s:
            continue
        best = r
        if r["score"] == s:
            return r["cum"]
    if best:
        return best["cum"]
    # 低于表底：按末行累计位次算（比表中所有人都靠后），并在 pick 里标注
    return rows[-1]["cum"] if not rows[-1].get("gt") else None


def score_for_rank(doc, rank):
    """位次 → 大致分数（取累计人数首次覆盖该位次的那一行）。"""
    rows = (doc or {}).get("score_rank") or []
    try:
        n = int(rank)
    except (TypeError, ValueError):
        return None
    for r in rows:
        if r["cum"] >= n:
            return r["score"]
    return rows[-1]["score"] if rows else None


def requirements_ok(require, subjects):
    """选科要求是否满足：True 满足 / False 不满足 / None 选科未知（需家长核对）。

    「不限」「不限(中外合办)」对谁都满足；其余按「＋」拆开，要求逐项都得选。
    """
    req = str(require or "").strip()
    base = re.sub(r"[（(].*?[）)]", "", req)
    if not base or base == "不限":
        return True
    # 江苏写「化学和生物」（都要）、个别省写「A或B」（任一）；北京写「物理＋化学」
    if "或" in base:
        need_any = [x for x in re.split(r"[或]", base) if x]
        need_all = []
    else:
        need_any = []
        need_all = [x for x in re.split(r"[＋+和、]", base) if x]
    if not need_all and not need_any:
        return True
    have = {_CN_SUBJECT.get(str(s).strip(), _CN_SUBJECT.get(str(s).strip()[:1], ""))
            for s in (subjects or [])}
    have = {h for h in have if h}
    if not have:
        return None
    if need_any:
        return any(n in have for n in need_any)
    return all(n in have for n in need_all)


def is_sino(req):
    t = str(req or "")
    return "中外合办" in t or "中外合作" in t or "联合培养" in t


def resolve_track(doc, subjects):
    """多科类省份（江苏）：按首选科目选表；识别不到首选时用默认科类并明示。

    返回 (科目类文档, 科类名, 首选是否明确)。单表省份原样返回。
    """
    tracks = (doc or {}).get("tracks")
    if not tracks:
        return doc, "", True
    subj = [str(x) for x in (subjects or [])]
    name = "物理" if "物理" in subj else ("历史" if "历史" in subj else "")
    explicit = bool(name)
    name = name or ((doc or {}).get("default_track") or "物理")
    tr = tracks.get(name)
    if not tr:
        return None, "", explicit
    out = dict(tr)
    out.update({"province": (doc or {}).get("province"), "year": (doc or {}).get("year"),
                "score_max": (doc or {}).get("score_max", 750)})
    return out, name, explicit


_MAJOR_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "major_alias.json")
_MAJOR_CACHE = {"stamp": None, "data": {}}


def _major_alias():
    """家长口语 → 专业名关键词（mtime 缓存，改 json 立即生效）。"""
    try:
        stamp = os.path.getmtime(_MAJOR_PATH)
    except OSError:
        return {}
    if _MAJOR_CACHE["stamp"] != stamp:
        try:
            raw = json.load(open(_MAJOR_PATH, encoding="utf-8-sig"))
        except (OSError, ValueError):
            return {}
        _MAJOR_CACHE.update(stamp=stamp, data=raw.get("intents") or {})
    return _MAJOR_CACHE["data"]


def detect_major(text):
    """问题里有没有「想学什么」：命中最长触发词的那个方向；没有返回 None。"""
    t = str(text or "")
    best = None
    for key, it in (_major_alias() or {}).items():
        for trig in it.get("triggers") or []:
            if trig and trig in t and (best is None or len(trig) > best[0]):
                best = (len(trig), {"id": key, "label": it.get("label") or key,
                                    "match": it.get("match") or []})
    return best[1] if best else None


def _major_hit(name, major):
    return bool(name) and any(k and k in name for k in (major or {}).get("match") or [])


def pick(doc, score, subjects=(), per_bucket=6, major=None):
    """按位次把院校专业组分成 冲/稳/保。返回 None 表示分数或数据不可用。

    同校多个专业组只保留最贴近你位次的一个（避免一张表全是同一所大学）。
    选科未知时不过滤，行上标 need_check，让家长自己核对专业组要求。

    两种省份差异（2026-12-15 接上海）：
    - 投档线表不带选科要求（doc.subjects_included=False）→ 一律不过滤、整表需核对；
    - 580 分以上只公布「N分及以上」（g["gte"]）→ 真实线未知，只按「冲」保守列出，
      且位次比按 N 分算；比我位次还靠后的（够不着 N 分线）直接不列。
    """
    doc, track, track_explicit = resolve_track(doc, subjects)
    if doc is None:
        return None
    top = int((doc or {}).get("score_max") or 750)
    if int(score) > top:  # 外省分数误填（上海 660 制 vs 北京 750 制）
        return None
    urank = rank_for_score(doc, score)
    if not urank:
        return None
    has_req = bool((doc or {}).get("subjects_included", True))
    groups = (doc or {}).get("groups") or []
    major_filter = None
    if major:
        if any(g.get("major") for g in groups):
            groups = [g for g in groups if _major_hit(g.get("major"), major)]
            major_filter = {"label": major.get("label") or "", "matched": len(groups)}
        else:
            # 只有院校专业组口径（北京/上海/江苏），没有专业名可比
            major_filter = {"label": major.get("label") or "", "unsupported": True}
    buckets = {"冲": [], "稳": [], "保": []}
    for g in groups:
        ok = requirements_ok(g.get("require"), subjects) if has_req else None
        if ok is False:
            continue
        gr = g.get("rank_pub") or rank_for_score(doc, g.get("score"))
        if not gr:
            continue
        if g.get("gte"):
            # 只公布了「N分及以上」：真实投档线未知，按 N 分当最宽松的线；
            # 连 N 分线都够不着（位次更靠后）的直接不列，够得着的只算「冲」。
            if urank > gr:
                continue
            buckets["冲"].append({
                "school": g.get("school"), "group": g.get("group"),
                "require": g.get("require"), "score": g.get("score"), "rank": gr,
                "ratio": round(gr / float(urank), 3),
                "sino": is_sino(g.get("require") or g.get("note")),
                "note": g.get("note") or "", "major": g.get("major") or "",
                "rank_note": g.get("rank_note") or "",
                "need_check": ok is None, "gte": True,
            })
            continue
        r = gr / float(urank)
        bucket = next((b for b, lo, hi in _BUCKETS
                       if lo <= r < (hi if hi is not None else float("inf"))), None)
        if not bucket:
            continue
        buckets[bucket].append({
            "school": g.get("school"), "group": g.get("group"), "require": g.get("require"),
            "score": g.get("score"), "rank": gr, "ratio": round(r, 3),
            "sino": is_sino(g.get("require") or g.get("note")),
            "note": g.get("note") or "", "major": g.get("major") or "",
            "rank_note": g.get("rank_note") or "",
            "need_check": ok is None,
        })
    out = {}
    for name, rows in buckets.items():
        # 同校只留最贴近位次的一组
        best = {}
        for row in rows:
            key = row["school"]
            if key not in best or abs(row["ratio"] - 1) < abs(best[key]["ratio"] - 1):
                best[key] = row
        rows = sorted(best.values(), key=lambda x: (abs(x["ratio"] - 1), x["score"]))
        out[name] = rows[:per_bucket]
    rows_sr = doc.get("score_rank") or []
    floor = rows_sr[-1]["score"] if rows_sr and not rows_sr[-1].get("gt") else None
    below = bool(floor is not None and int(score) < floor)
    # 投档线表本身的最低分（北京 2026 为 429，低于一分一段表覆盖的 380）：
    # 保档空缺时告诉家长「表内没有更低的院校专业组」，而不是静默少一档。
    table_min = min((g.get("score") or 0 for g in groups), default=0) or None
    return {"user_rank": urank, "score": int(score), "buckets": out,
            "total": {k: len(v) for k, v in buckets.items()},
            "below_floor": below, "floor": floor, "table_min": table_min,
            "track": track, "track_explicit": track_explicit,
            "major_filter": major_filter}


def find_score(text):
    """从家长原话里找高考总分：『620分』『总分 620』『估分 620』——只认 400–750。"""
    t = str(text or "")
    pats = (r"(\d{3})\s*分", r"(?:总分|估分|考了|考|分数|成绩)\s*[:：]?\s*(\d{3})")
    for pat in pats:
        for m in re.finditer(pat, t):
            v = int(m.group(1))
            if 400 <= v <= 750:
                return v
    return None


_SEL_WORDS = re.compile(r"选科|选了|选的是|组合|科目|加|考")


def find_subjects(text):
    """从原话里找**选科**：「物化生」「选了物理、化学、生物」——只认 6 科。

    单一的「物理/生物」必须是选科语境（±12 字内有「选科/选了/组合/科目」），
    否则「想往物理学方向发展」会被误当成选了物理（方向 ≠ 选科）。
    """
    t = str(text or "")
    out = []
    # 连写（物化生 / 物化史 / 理化生）本身就是选科写法
    for m in re.finditer(r"物化生|物化地|物化政|物化史|物生史|物生地|史地政|理化生|政史地", t):
        for ch in m.group(0):
            s = _SUBJECT_ALIAS.get(ch)
            if s and s not in out:
                out.append(s)
    if out:
        return out[:3]
    for m in re.finditer(r"(物理|化学|生物|历史|政治|地理)", t):
        window = t[max(0, m.start() - 12):m.end() + 12]
        if not _SEL_WORDS.search(window):
            continue
        s = _CN_SUBJECT.get(m.group(1))
        if s and s not in out:
            out.append(s)
    return out[:3]


def format_pick(res, doc):
    """冲/稳/保 → Markdown。位次为主、分数为辅（ADR 一致口径）。"""
    if not res:
        return ""
    y = (doc or {}).get("year")
    prov = (doc or {}).get("province") or "北京"
    rank = res["user_rank"]
    rank_scope = (doc or {}).get("rank_scope") or "全部考生"
    scope_txt = "" if rank_scope == "全部考生" else "（%s中的位次）" % rank_scope
    has_req = bool((doc or {}).get("subjects_included", True))
    has_gte = any(r.get("gte") for rows in (res.get("buckets") or {}).values() for r in rows)
    track = res.get("track") or ""
    track_txt = ("·%s类" % track) if track else ""
    unit = "全市" if prov in ("北京", "上海") else "全省"
    batch = (doc or {}).get("batch") or "本科普通批"
    has_major = any(r.get("major") for rows in (res.get("buckets") or {}).values() for r in rows)
    what = "院校专业参考" if has_major else "院校专业组参考"
    head = ["### 按本次分数的%s（%s %s %s%s）" % (what, prov, y, batch, track_txt), "",
            "你的分数 %d 分，对应%s约第 %d 名%s。下表按**位次**比对，"
            "分数与位次换算取自同一年的一分一段；「冲」= 录取位次比你靠前，"
            "「稳」= 与你相当，「保」= 比你靠后（不设距离上限，每档按贴近度列前 6 个）。"
            % (res["score"], unit, rank, scope_txt), "",
            ("> 投档线是该专业的最低投档总分，不等于录取承诺；同分再比语文/数学/外语。"
             if has_major else
             "> 投档线是院校专业组的最低投档总分，不等于某个专业的录取线；同分再比语文/数学/外语。")
            + ("" if has_req else
               "本省投档线表**不带选科要求**，下表没有按选科过滤，每一行都要对照当年招生专业目录核对。")
            + ("标注「需核对选科」的行表示尚未确认孩子的选科，请对照专业组要求。" if has_req else ""), ""]
    if has_gte:
        head.insert(4, "> 标注「N分及以上」的院校专业组只公布了分数下限（高分考生逐人告知），"
                       "真实投档线未公布；这些组按 N 分估算位次，只列在「冲」档，仅供参考。")
    if track and not res.get("track_explicit"):
        head.insert(4, "> 问题里没有识别到首选科目，先按**%s类**展示；若孩子首选历史，"
                       "请说明选科后重新提问。" % track)
    if (doc or {}).get("score_from_rank"):
        head.insert(4, "> 山东官方只公布投档**最低位次**，表内分数是按当年一分一段表由位次换算的"
                       "（估分仅供参考，判断以位次为准）。")
    mf = res.get("major_filter") or {}
    if mf.get("unsupported"):
        head.insert(4, "> 问题里提到想学「%s」；本省收录的是院校专业组口径（表里没有专业名），"
                       "无法按专业意向筛选，下表仍是全部专业组，选专业要对照当年招生计划。"
                       % mf.get("label"))
    elif mf.get("matched"):
        head.insert(4, "> 已按专业意向「%s」筛选：下表只列专业名匹配的专业（共 %d 个）。"
                       % (mf.get("label"), mf["matched"]))
    if res.get("below_floor"):
        head.insert(4, "> 你的分数低于一分一段表覆盖范围（表中最低 %d 分），下表只说明与本科表内"
                       "最低分院校组的差距，不代表录取希望。" % res["floor"])
    lines = list(head)
    if mf.get("matched") == 0:
        lines += ["> 本次收录的 %d 个专业里没有与「%s」相关的专业；请不要推荐其他方向，"
                  "按 %s 当年招生计划另行查找。" % (len((doc or {}).get("groups") or []),
                                              mf.get("label"), prov), ""]
        return "\n".join(lines).strip()
    kw = "专业" if has_major else "院校专业组"
    gaps = {
        "冲": "「冲」档空缺：表内没有录取位次比你更靠前的%s。" % kw,
        "稳": ("「稳」档空缺：位次与你相当的%s不在表内（多为选科要求不符或该年未投档）。" % kw
               if has_req else
               "「稳」档空缺：位次与你相当的%s不在表内（该年未投档或未收录；"
               "本省投档线表不含选科要求，这里没有按选科过滤）。" % kw),
        "保": "「保」档空缺：表内没有比你位次更靠后的%s（投档线表最低 %d 分），"
              "保底院校请按本省当年招生计划另行选择。" % (kw, res.get("table_min") or res.get("floor") or 0),
    }
    for bucket in ("冲", "稳", "保"):
        rows = res["buckets"].get(bucket) or []
        if not rows:
            lines += ["> " + gaps[bucket], ""]
            continue
        score_col = ("%s 换算分（按位次）" % y) if (doc or {}).get("score_from_rank") \
            else ("%s 最低投档分" % y)
        lines += ["| %s | 院校 | %s | 选科要求 | %s | 对应位次 |"
                  % (bucket, "专业" if has_major else "专业组", score_col),
                  "|---|---|---|---|---|---|"]
        for r in rows:
            flags = []
            if r.get("note"):
                flags.append(r["note"])
            elif r["sino"]:
                flags.append("中外合办")
            if r["need_check"] and has_req:
                flags.append("需核对选科")
            if r.get("gte"):
                flags.append("投档线未公布")
            note = ("（%s）" % "、".join(flags)) if flags else ""
            lines.append("| %s | %s%s | %s | %s | %s | %s |" % (
                bucket, r["school"], note, r.get("major") or r["group"], r["require"] or "—",
                ("%d分及以上" % r["score"]) if r.get("gte") else "%d" % r["score"],
                r.get("rank_note") or ("—" if r.get("gte") else "%d" % r["rank"])))
        lines.append("")
    return "\n".join(lines).strip()
