# -*- coding: utf-8 -*-
"""回答闸门（ADR-0088）：制度口径过滤、口径标注、要点校验、长度裁剪。

这四件事都是「可判定但模型自觉靠不住」的结构约束，所以按项目既有约定
（AGENTS.md：可数的结构必须由 Python 兜住）集中在代码里做，不放提示词。

四个闸门各自的 trace code：

- `E-14 制度口径`：语料 frontmatter 的 `适用范围：` 与本问题制度不符时，
  ① 删掉本制度下不存在的组合行（3+1+2 里「物理+历史」并选），
  ② 给每条证据补 `scope` 字段，供提示词标注口径。
- `G-18 要点缺失`：按 `intent.point_groups` 里命中的要点组校验答案，
  缺的要点补一轮定向补写（失败就留痕降级，不改正文）。
- `G-12 超长裁剪`：`max_chars` 超限时按小节边界裁剪，保留尾章。

实现约束：纯标准库；语料目录通过 `RUKU_DIR` 覆盖；扫描结果进程内缓存，
按文件 mtime 失效。
"""
import json
import os
import re
import datetime

import qclog

LOG = qclog.get("app")

RUKU_DIR = os.environ.get("RUKU_DIR") or r"D:\项目\261106\doc\ruku"

# ── 1. 适用范围（语料 frontmatter） ──────────────────────────────

_SCOPE_RE = re.compile(r"适用范围：([^\n｜|]+)")
_SCOPE_CACHE = {}       # file_name -> (mtime, scope)
_SCOPE_LOADED = False
_SCOPE_DISK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "data", ".scope_index.json")


def _read_disk_cache():
    try:
        with open(_SCOPE_DISK, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(obj, dict) or obj.get("root") != RUKU_DIR:
        return None
    return obj.get("map") or None


def _write_disk_cache(mp):
    try:
        os.makedirs(os.path.dirname(_SCOPE_DISK), exist_ok=True)
        with open(_SCOPE_DISK, "w", encoding="utf-8") as f:
            json.dump({"root": RUKU_DIR, "map": mp}, f, ensure_ascii=False)
    except OSError:
        pass


def _index_scope():
    """把 doc/ruku 下全部 md 的 `适用范围` 扫进缓存（懒加载，一次）。

    文件名是检索侧唯一能拿到的东西（chunk 正文里的 frontmatter 在切块时
    已经被剥掉），所以按 basename 建索引；同名的多份副本取先扫到的，
    不影响结论（集群里同源文件 frontmatter 一致）。

    全量扫描实测约 10 秒（1043 份文件），所以结果落盘缓存到
    `data/.scope_index.json`（gitignore），按 RUKU_DIR 区分；删文件重扫。
    """
    global _SCOPE_LOADED
    if _SCOPE_LOADED:
        return
    _SCOPE_LOADED = True
    disk = _read_disk_cache()
    if disk:
        _SCOPE_CACHE.update(disk)
        LOG.info("[E-14] 语料口径索引 | 读缓存 %d 份带适用范围", len(_SCOPE_CACHE))
        return
    n = 0
    if not os.path.isdir(RUKU_DIR):
        LOG.warning("[E-14] 语料目录不存在，口径过滤关闭：%s", RUKU_DIR)
        return
    for root, _dirs, files in os.walk(RUKU_DIR):
        for fn in files:
            if not fn.lower().endswith(".md"):
                continue
            path = os.path.join(root, fn)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    head = f.read(1500)
            except OSError:
                continue
            m = _SCOPE_RE.search(head)
            if not m:
                continue
            _SCOPE_CACHE[fn] = (os.path.getmtime(path), m.group(1).strip())
            n += 1
    LOG.info("[E-14] 语料口径索引 | %d 份带适用范围", n)
    _write_disk_cache({k: v[1] for k, v in _SCOPE_CACHE.items()})


def scope_of(file_name):
    """按入库文件名取「适用范围」；没有该字段返回空串（按全国通用处理）。"""
    _index_scope()
    fn = os.path.basename(str(file_name or ""))
    hit = _SCOPE_CACHE.get(fn)
    if not hit:
        return ""
    # 盘缓存存的是纯字符串，内存缓存存 (mtime, scope)，两种都认
    return hit[1] if isinstance(hit, (tuple, list)) else hit


def _scope_province(scope):
    """从「北京/2027版」这类取值里抽出省级名；全国类返回空串。"""
    s = str(scope or "").strip()
    if not s:
        return ""
    if s.startswith("全国"):
        return ""
    head = re.split(r"[/、，,\s]", s)[0]
    return head if head and head != "全国" else ""


# ── 1b. 来源层级与内部词（ADR-0100） ─────────────────────────────
# 内部课程名不进正文，但非官方属性必须保留：家长课/授课版/第N讲统一展示为
# 「通用培训资料（非官方）」。只改展示，不删证据、不改检索分数。
_INTERNAL_RE = re.compile(r"家长课|授课版|第\s*\d+\s*讲|全国通用\s*[（(]\s*家长课\s*[）)]")
TRAINING_LABEL = "通用培训资料（非官方）"


def internal_word_hits(text):
    """回答里残留的内部课程名（家长课/授课版/第N讲）；空列表=通过。"""
    return sorted(set(m.group(0) for m in _INTERNAL_RE.finditer(str(text or ""))))


def clean_internal_words(text):
    """把内部课程名替换成对外层级名；保留「非官方」属性，且不重复套壳。"""
    t = str(text or "")
    if not t:
        return t
    t = re.sub(r"全国通用\s*[（(]\s*家长课\s*[）)]", TRAINING_LABEL, t)
    t = re.sub(r"[（(]\s*授课版\s*[）)]", TRAINING_LABEL, t)
    t = re.sub(r"授课版", TRAINING_LABEL, t)
    t = re.sub(r"家长课", TRAINING_LABEL, t)
    t = re.sub(r"第\s*\d+\s*讲\s*[-—–－:：·、]?\s*", TRAINING_LABEL, t)
    # 统一「通用培训资料口径（非官方）」的写法，避免重复套上（非官方）。
    t = re.sub(r"通用培训资料\s*[（(]\s*非官方\s*[）)]\s*口径\s*[（(]\s*非官方\s*[）)]",
               "通用培训资料口径（非官方）", t)
    t = re.sub(r"通用培训资料\s*[（(]\s*非官方\s*[）)]\s*口径",
               "通用培训资料口径（非官方）", t)
    # 折叠相邻的重复标注，再给裸的「通用培训资料」补上非官方层级。
    old = None
    while old != t:
        old = t
        t = t.replace(TRAINING_LABEL + TRAINING_LABEL, TRAINING_LABEL)
        t = re.sub(re.escape(TRAINING_LABEL) + r"(?:\s*[（(]\s*非官方\s*[）)])+",
                   TRAINING_LABEL, t)
    t = re.sub(r"通用培训资料(?!(?:口径)?\s*[（(]\s*非官方\s*[）)])", TRAINING_LABEL, t)
    t = t.replace("（非官方）（非官方）", "（非官方）")
    return t


def display_scope(scope):
    """适用范围展示值：去掉内部课程名，保留全国/省份与来源层级。"""
    return clean_internal_words(str(scope or "").strip())


def is_training_source(ev):
    """证据是否属于通用培训资料（含旧 scope/文件名中的内部标记）。"""
    e = ev or {}
    if e.get("training") is True or e.get("source_tier") == "non_official_training":
        return True
    blob = " ".join(str(e.get(k) or "") for k in
                      ("file_name", "title", "source", "scope", "credibility",
                       "scope_display", "display_scope", "source_label"))
    return bool(_INTERNAL_RE.search(blob)) or "授课版" in blob


def is_official_source(ev):
    """证据是否属于官方来源（本地官方规则或联网 tier=official）；培训优先排除。"""
    e = ev or {}
    if is_training_source(e):
        return False
    if e.get("tier") == "official" or e.get("official") is True:
        return True
    return ("官方" in str(e.get("credibility") or "")
            or "官方" in str(e.get("source_label") or ""))


def _mode_from_text(s):
    from core import child as child_mod
    return child_mod.question_mode(s)


def evidence_mode(ev, scope=""):
    """单条证据的制度标注：3+3 / 3+1+2 / general / ''（未标注）。"""
    e = ev or {}
    preset = str(e.get("system_mode") or "").strip()
    if preset in ("3+3", "3+1+2", "general"):
        return preset
    prov = _scope_province(scope)
    if prov:
        from core import child as child_mod
        return child_mod.province_mode(prov)
    blob = " ".join(str(e.get(k) or "") for k in ("scope", "title", "file_name"))
    m = _mode_from_text(blob)
    if m:
        return m
    s = str(scope or "").strip()
    if s.startswith("全国") or is_training_source(e):
        return "general"
    return ""


# ── 2. 本制度下不存在的组合（存在性错误） ─────────────────────────
#
# 「3+1+2」里物理与历史是互斥的首选科目，一批「适用范围：北京」的语料
# （06-073/074/075、第8讲的 20 种组合表）却把「物理+化学+历史」列为合法
# 组合——照抄进 3+1+2 的答案就是硬错。只删「组合样式的短行」：正文里
# 讲「物理和历史二选一」这类说明不在删除范围（长度与形态都能区分）。

_IMPOSSIBLE = re.compile(
    r"物(?:理)?\s*[+＋、/]\s*(?:化学|生物|政治|地理)\s*[+＋、/]\s*历史"
    r"|物(?:理)?\s*[+＋、/]\s*历史"
    r"|物化史|物生史|物政史|物地史"
)


def _strip_line_combo(text, mode, rid):
    """删掉与本题制度冲突的组合行，返回 (新文本, 删了几行)。"""
    if mode != "3+1+2":
        return text, 0
    out, dropped = [], 0
    for line in text.split("\n"):
        core = line.strip()
        # 只动「短行」：表格行、列表项、组合枚举。长段落可能是辨析说明，保留。
        if core and len(core) <= 120 and _IMPOSSIBLE.search(core) and "3+3" not in core:
            dropped += 1
            continue
        out.append(line)
    if dropped:
        LOG.info("[%s] E-14 制度口径剔除 | 3+1+2 下不存在的组合行 %d 行", rid, dropped)
    return "\n".join(out), dropped


def apply_scope(evidence, question, rid=None, question_mode=None, child=None):
    """E-14：按问题制度清洗证据 + 给每条补 `scope`，返回 (evidence, info)。

    info 记 dropped_lines / scoped_items / mismatch_items，供日志与测试读。
    """
    from core import child as child_mod
    mode = question_mode or child_mod.question_mode(question, child)
    info = {"mode": mode, "dropped_lines": 0, "scoped_items": 0, "mismatch_items": 0,
            "mismatches": [], "training_items": 0}
    for ev in evidence or []:
        sc = scope_of(ev.get("file_name") or ev.get("source") or "")
        training = is_training_source(ev)
        ev_mode = evidence_mode(ev, sc)
        ev["system_mode"] = ev_mode
        ev["training"] = bool(training)
        ev["source_label"] = (TRAINING_LABEL if training else
                              ("官方" if "官方" in str(ev.get("credibility") or "")
                               or ev.get("tier") == "official" else
                               str(ev.get("credibility") or "未标注")))
        prov = _scope_province(sc)
        relation = "unknown"
        if training:
            relation = "training"
            info["training_items"] += 1
        elif prov:
            relation = "local"
        elif sc.startswith("全国"):
            relation = "general"
        # 跨制度隔离不只发生在「有省名」的适用范围上：标题/文件名标了 3+1+2
        # 的全国通用资料，对 3+3（北京）题同样是异制度证据，必须标 incompatible，
        # 但不删除整份（只作外省对照/培训参考）。
        mismatch = bool(mode and ev_mode in ("3+3", "3+1+2") and ev_mode != mode)
        if mismatch:
            if not training:
                relation = "foreign"
            info["mismatch_items"] += 1
            info["mismatches"].append({"id": ev.get("id"), "scope": sc,
                                         "mode": ev_mode})
            ev["incompatible"] = True
        ev["scope_relation"] = relation
        if sc:
            ev["scope"] = sc
            info["scoped_items"] += 1
            disp = display_scope(sc)
            if mismatch:
                disp += "（%s制度，外省对照，不适用于本题）" % ev_mode
            ev["scope_display"] = disp
        if ev.get("content"):
            ev["content"], n = _strip_line_combo(ev["content"], mode, rid or "-")
            info["dropped_lines"] += n
    if info["scoped_items"]:
        LOG.info("[%s] E-14 制度口径 | 本题=%s | 带口径段=%d | 口径不符段=%d | 剔除组合行=%d",
                 rid or "-", mode or "-", info["scoped_items"],
                 info["mismatch_items"], info["dropped_lines"])
    return evidence, info


# ── 2b. 生成后制度隔离、状态收口与声明补写（ADR-0100） ─────────────

_FOREIGN_33 = re.compile(r"首选(?:科目|物理|历史)|物理类|历史类|再选科目|专业覆盖率|覆盖率")
_SAFE_33 = re.compile(r"3\s*[+＋]\s*1\s*[+＋]\s*2|外省|其他省|全国|多省|广东|河北|江苏|河南|四川|不适用|不是|并非|没有首选|不存在|不同于|区别|对比|相比|而北京|以.{0,12}为例"
                      r"|不设|不区分|不采用|不涉及|不实行|不按|不分")


def _sentences(text):
    # 保留句末标点与换行，按完整句处理，避免拆开「不是…而是…」的否定。
    return re.findall(r"[^。！？!?\n]*(?:[。！？!?]|\n|$)", text or "")


def enforce_mode_isolation(text, mode, rid=None):
    """把异制度的肯定断言从正文剥离，保留否定/对比/外省/全国说明。返回 (text, removed)。"""
    t = str(text or "")
    if mode != "3+3" or not t:
        return t, 0
    kept, removed = [], 0
    for seg in _sentences(t):
        if not seg:
            continue
        if _FOREIGN_33.search(seg) and not _SAFE_33.search(seg):
            removed += 1
            continue
        kept.append(seg)
    if not removed:
        return t, 0
    body = "".join(kept).strip()
    decl = ("说明：本题按 3+3（6 选 3）口径作答，不分首选科目；"
            "3+1+2 的首选物理/历史、历史类组合与专业覆盖率仅适用于外省，"
            "不能作为本地结论。")
    out = decl + ("\n\n" + body if body else "")
    LOG.info("[%s] E-14 制度口径后验 | 本题=%s | 剥离异制度肯定断言 %d 句",
             rid or "-", mode, removed)
    return out, removed


_PERSONAL_STATE = re.compile(
    r"早已(?:定下|选定|确定)|已经(?:选定|确定|选好)(?:了)?(?:选科|选考|科目|组合)"
    r"|正是.{0,12}(?:选科|定选).{0,4}窗口|现在正是.{0,10}窗口|现在就是选科窗口|正在选科窗口")
_COND_HEAD = re.compile(r"^\s*(?:如果|若|假如|倘若|要是|是否)")


def _self_report(question, context=None):
    blob = "%s %s" % (question or "", context or "")
    return bool(re.search(r"已经选|已选|选定|选了.{0,6}(?:物|化|生|政|史|地)|没选|未选|尚未选|选科进度|正在选科|选的是", blob))


def soften_personal_state(text, question, context=None):
    """无家长自述时，把「选科早已定下/正是窗口」改写成条件分支。"""
    if _self_report(question, context):
        return text
    out, changed = [], 0
    for seg in _sentences(str(text or "")):
        if _COND_HEAD.search(seg) or "是否" in seg or seg.rstrip().endswith(("？", "?")):
            out.append(seg)
            continue
        if _PERSONAL_STATE.search(seg):
            changed += 1
            if "核对" in seg:
                out.append("如果孩子此前已经选过科（具体以学校安排为准），现在应重点核对科目要求与学校规则；如果尚未选科，请先按学校当前安排完成选科。")
            else:
                out.append("如果孩子尚未选科，是否仍在选科窗口、何时选科，以学校教务当年安排为准；如果此前已经选过科，请重点核对目标专业要求与学校确认规则。")
            if seg.endswith("\n"):
                out.append("\n")
        else:
            out.append(seg)
    return "".join(out) if changed else text


# ── 2c. 通用培训口径不能写成官方确定结论（ADR-0100 增补） ─────────────
# 首部 SOURCE 声明只划了整篇边界；模型仍会把培训资料里的院校选科要求
# 抄成「绝大多数院校要求…」「…同样满足」的确定事实（Q4 live 事故）。
# 终稿确定性后验：逐句找带培训证据的报考断言，句首标口径且要求逐校查当年目录；
# 已带官方引用的句子、条件句、已带免责声明的句子、单纯行动建议一律不动。
_TRAIN_CLAIM_RE = re.compile(
    r"(?:绝大多数|多数|大部分|部分|不少|很多|多数普通)?(?:院校|医学院|医学院校|高校|专业组|招生单位|学校)"
    r".{0,24}(?:要求|必选|必考|选科|选考|录取|退档|门槛|底线|硬限制|硬门槛|可报|能报|报不了|不能录|不予录取|同样满足|满足|受限|加分)"
    r"|(?:物化|物理|化学|生物|地理|政治).{0,10}(?:必选|必考|底线|门槛|硬门槛|加分项|三科齐全|齐全|决定)"
    r"|(?:选科门槛|物化是底线|物化.{0,4}底线|生物看.{0,4}层次)"
    r"|(?:所以结论是|结论是|因此).{0,24}(?:必选|物化|必考|打底)"
    r"|(?:同样满足|满足).{0,16}(?:报考要求|选科要求|录取要求|专业要求)"
    r"|(?:没选|不选|放弃).{0,6}(?:也能|也可|还是).{0,3}报.{0,12}(?:多数|绝大多数|普通)?(?:院校|高校|专业)"
    r"|(?:院校层次|目标院校).{0,8}越.{0,2}高.{0,14}越(?:不可少|关键|重要|必要)"
    r"|(?:选科要求|选考要求|报考要求|招生要求).{0,24}(?:调整|变化|改为|均可|二选一|不限)"
    r"|(?:改为|调整为).{0,16}(?:均可|二选一|任选)"
    r"|(?:高校|院校|学校).{0,24}(?:改为|调整为|均可|二选一)"
    r"|(?:也能|可报|能报|可以报).{0,16}(?:多数|绝大多数|普通院校|部分院校|院校|高校|大学)"
    r"|(?:化学|生物|物理|历史|政治|地理).{0,12}(?:至少|只需|即可|二选一|任选|选考\s*[12一二]\s*门)"
    r"|(?:物理|化学|生物|历史|政治|地理)(?:[、，,和与+＋]?(?:物理|化学|生物|历史|政治|地理)){0,2}.{0,10}(?:必须|一定要|不能少|得占|要占)")
_TRAIN_CLAIM_SAFE_RE = re.compile(
    r"通用培训资料|非官方|仅供参考|非确定结论|具体以|以.{0,24}为准|核对|咨询|建议|请|\?|？")
_TRAIN_CLAIM_HARD_SAFE_RE = re.compile(r"通用培训资料|非官方|仅供参考|非确定结论|\?|？")
_TRAIN_CLAIM_STRONG_RE = re.compile(
    r"同样满足|满足.{0,16}(?:报考要求|选科要求|录取要求|专业要求)|绝大多数|多数院校|大部分院校|"
    r"九成|越不可少|也能报")
_TRAIN_CLAIM_COND_RE = re.compile(r"^\s*(?:\*\*)?(?:如果|若|假如|倘若|要是|是否)")
_TRAIN_REF_RE = re.compile(r"\[(\d+)\]")
TRAIN_CLAIM_MARK = "（通用培训资料口径（非官方），仅供参考、非确定结论；需逐校查当年招生专业目录和招生章程）："
TRAIN_HEAD_MARK = "（通用培训资料口径（非官方），仅供参考、非确定结论；需逐校查当年招生专业目录和章程）"
TRAIN_TABLE_MARK = "（下表为通用培训资料口径（非官方），仅供参考、非确定结论；需逐校查当年招生专业目录和招生章程）"
_TABLE_BLOCK_RE = re.compile(r"(?m)^(?:[ \t]*\|[^\n]*(?:\n|$))+")
_TABLE_HINT_RE = re.compile(r"选科要求|选考要求|报考要求|选科建议|门槛|档位|适用院校")
_TABLE_SAFE_RE = re.compile(r"通用培训资料|非官方|仅供参考|非确定结论")


def _qualify_one_segment(seg):
    """给一句培训口径的报考断言加句首归属，保留列表/标题/加粗 Markdown 结构。"""
    nl = seg[len(seg.rstrip("\n")):]
    line = seg.rstrip("\n")
    m = re.match(r"^(\s*(?:[-*+]\s+|\d+[.、)]\s*)?)(.*)$", line, re.S)
    if not m:
        return TRAIN_CLAIM_MARK + line + nl
    lead, body = m.group(1), m.group(2)
    if body.startswith("**") and body.endswith("**") and len(body) > 4:
        body = "**" + TRAIN_HEAD_MARK + body[2:]
    else:
        # 「所以结论是：」是模型自己的断言框架，标口径后去掉，避免像官方结论。
        body = re.sub(r"^(?:所以)?结论是[:：]\s*", "", body)
        body = TRAIN_CLAIM_MARK + body
    return lead + body + nl


def _claim_needs_mark(seg, refs=(), training_ids=()):
    """这一句是否要标培训口径：软免责词不能豁免带强断言的混合句。"""
    if not _TRAIN_CLAIM_RE.search(seg):
        return False
    if _TRAIN_CLAIM_COND_RE.search(seg):
        return False
    if seg.lstrip().startswith(("#", "```", "|")):
        return False
    if _TRAIN_CLAIM_HARD_SAFE_RE.search(seg):
        return False
    if not _TRAIN_CLAIM_SAFE_RE.search(seg):
        return True
    if _TRAIN_CLAIM_STRONG_RE.search(seg):
        return True
    return bool(refs and training_ids and (set(refs) & set(training_ids)))


def qualify_training_claims(text, evidence=None, rid=None):
    """把培训来源的院校/专业报考断言逐句标成非官方口径。返回 (text, changed)。

    只认两类句子：① 引用了培训证据的；② 没带引用、但句式是确定的报考断言。
    引用里只要出现官方来源就跳过（官方结论不改）；条件句/建议句/已有声明跳过。
    """
    t = str(text or "")
    if not t:
        return t, 0
    evs = list(evidence or [])
    training_ids, official_ids = set(), set()
    for e in evs:
        try:
            eid = int(e.get("id"))
        except (TypeError, ValueError):
            continue
        if is_official_source(e):
            official_ids.add(eid)
        elif is_training_source(e):
            training_ids.add(eid)
    if not training_ids and not any(is_training_source(e) for e in evs):
        return t, 0
    changed = 0

    def _table_repl(m):
        nonlocal changed
        block = m.group(0)
        rows = block.splitlines()
        _has_official = False
        for row in rows:
            refs0 = set(int(x) for x in _TRAIN_REF_RE.findall(row))
            if refs0 and (refs0 & official_ids):
                _has_official = True
                break
        # 表内已有官方引用：整表按官方口径呈现，表头的「选科要求」等词
        # 不能把官方表误标成通用培训表。
        if _has_official:
            return block
        if (not _has_official and not _TABLE_SAFE_RE.search(block)
                and any(_TABLE_HINT_RE.search(r) for r in rows)):
            changed += 1
            return TRAIN_TABLE_MARK + "\n" + block
        for row in rows:
            refs = set(int(x) for x in _TRAIN_REF_RE.findall(row))
            if refs and (refs & official_ids):
                continue
            if refs and training_ids and not (refs & training_ids):
                continue
            _row_refs_t = bool(refs and training_ids and (refs & training_ids))
            if (_TRAIN_CLAIM_RE.search(row)
                    and not _TRAIN_CLAIM_HARD_SAFE_RE.search(row)
                    and (not _TRAIN_CLAIM_SAFE_RE.search(row)
                         or _TRAIN_CLAIM_STRONG_RE.search(row)
                         or _row_refs_t)):
                changed += 1
                return TRAIN_TABLE_MARK + "\n" + block
        return block

    t = _TABLE_BLOCK_RE.sub(_table_repl, t)
    out = []
    for seg in _sentences(t):
        if not seg:
            continue
        if seg.lstrip().startswith("|"):
            out.append(seg)
            continue
        refs = set(int(x) for x in _TRAIN_REF_RE.findall(seg))
        if refs and (refs & official_ids):
            out.append(seg)
            continue
        if refs and training_ids and not (refs & training_ids):
            out.append(seg)
            continue
        if _claim_needs_mark(seg, refs, training_ids):
            out.append(_qualify_one_segment(seg))
            changed += 1
        else:
            out.append(seg)
    if changed:
        LOG.info("[%s] ADR-0100 培训口径后验 | 非官方/逐校核对标注 %d 处", rid or "-", changed)
    return "".join(out) if changed else t, changed


def _parse_cohort(audit_note):
    m = re.search(r"本轮按\s*(20\d{2})\s*届([^作]*)作答", str(audit_note or ""))
    if not m:
        return None
    return {"year": int(m.group(1)), "grade": m.group(2).strip()}


_DATE_SPAN = re.compile(
    r"(?<!\d)(20\d{2})\s*年\s*(\d{1,2})\s*月(?:\s*\d{1,2}\s*[日号])?"
    r"(?:\s*(?:至|到|~|～|—|-)\s*(?:20\d{2}\s*年\s*)?(?:\d{1,2}\s*月\s*)?(?:\d{1,2}\s*[日号])?)?")


def cohort_declaration_present(text, cohort):
    if not cohort:
        return True
    y = int(cohort.get("year") or 0)
    prev = y - 1
    t = str(text or "")
    has_prev = bool(re.search(r"%d\s*届" % prev, t))
    has_next = bool(re.search(r"%d\s*届" % y, t))
    has_not = ("不是" in t or "并非" in t or "不适用" in t)
    return has_prev and has_next and has_not


def _tag_past_dates(text, cohort, today=None):
    if not cohort:
        return text, 0
    y = int(cohort.get("year") or 0)
    prev = y - 1
    today = today or datetime.date.today()
    n = 0

    def repl(m):
        nonlocal n
        try:
            dt = datetime.date(int(m.group(1)), int(m.group(2)), 1)
        except ValueError:
            return m.group(0)
        dm = re.search(r"年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", m.group(0))
        if dm:
            try:
                dt = datetime.date(int(m.group(1)), int(dm.group(1)), int(dm.group(2)))
            except ValueError:
                pass
        tail = text[m.end():m.end() + 12]
        # 上一届（prev 届）的流程日期可能跨 prev-1 与 prev 两个自然年（如 2027 届
        # 高三的 2026-11 报名节点）；只标这两年之内、且今天之前已过去的日期，
        # 更早年份与未来日期保持原样。
        if dt.year not in (prev - 1, prev) or dt >= today or "已过" in tail:
            return m.group(0)
        n += 1
        return m.group(0) + "（%d届，已过）" % prev

    out = _DATE_SPAN.sub(repl, text)
    return out, n


def _decl_head(text, decl, key):
    if not decl:
        return text
    t = str(text or "")
    # 必写声明必须真的在最前面；正文别处提过届别/省份不算已声明。
    return decl + ("\n\n" + t if t else "")


def finalize_answer(question, answer, evidence=None, note="", audit=None, child=None,
                    today=None, rid=None, context=None):
    """流结束时确定性收口：清内部词、制度隔离、状态条件化、必写声明、旧届日期标注。

    audit 来自 /api/prepare 的 coverage['answer_gate']：
      {mode, mismatch_items, web_gap:{...}, cohort:{year,grade,...}}
    返回 (最终文本, info)；info 供日志/测试读，不动证据原文。
    """
    from core import child as child_mod
    t = clean_internal_words(str(answer or ""))
    aud = audit if isinstance(audit, dict) else {}
    mode = aud.get("mode") or child_mod.question_mode(question, child)
    info = {"mode": mode, "internal_fixed": 0, "mode_removed": 0,
            "state_fixed": 0, "declarations": [], "date_tags": 0, "training_claims": 0,
            "w15_triggered": False, "w15_draft_disclosed": False, "w15_injected": False}
    info["internal_fixed"] = len(internal_word_hits(answer or ""))
    t, n = enforce_mode_isolation(t, mode, rid)
    info["mode_removed"] = n
    before = t
    t = soften_personal_state(t, question, context)
    if t != before:
        info["state_fixed"] = max(1, len(_PERSONAL_STATE.findall(before)))
    t, info["training_claims"] = qualify_training_claims(t, evidence, rid)
    heads = []
    cohort = aud.get("cohort") or _parse_cohort(note)
    if isinstance(cohort, dict) and cohort.get("year"):
        y = int(cohort["year"])
        g = str(cohort.get("grade") or "高中")
        prev = y - 1
        # 不得承诺无官方依据的「顺延一年」。
        t = re.sub(r"(?:可以)?(?:顺延|推迟|延后)(?:一年|到下一年|至下一年)",
                   "通常按年度发布，具体以当年官方通知为准", t)
        decl = ("说明：以下引用的 %d 届（上届）报名/补报/调整节点，是上一届流程，"
                "不是 %d 届%s孩子本轮可走的窗口；%d 届安排尚未公布，"
                "具体以当年官方通知为准，不承诺顺延。" % (prev, y, g, y))
        if not cohort_declaration_present(t[:260], cohort):
            heads.append(decl)
            info["declarations"].append("G-19")
        t, n = _tag_past_dates(t, cohort, today)
        info["date_tags"] = n
    # 地域口径：家长明说的单省 > 档案省（全国/外省类问法不套档案省），
    # 缺失时用「当地」泛称，不能把广东/全国题也一概写成「非北京本地数据」。
    provs = child_mod.explicit_province(question)
    if (not provs and isinstance(child, dict)
            and not any(w in str(question or "") for w in
                        ("全国", "国家", "外省", "异地", "各省", "通用", "不分省"))):
        _p = str(child.get("province") or "").strip()
        if _p:
            provs = [_p]
    where_prov = provs[0] if len(provs) == 1 else ""
    gap = aud.get("web_gap") or {}
    if not gap and note and ("未找到能直接支撑该缺项的官方材料" in note or "W-15" in note):
        gap = {"missing": "官方缺口"}
    if gap:
        info["w15_triggered"] = True
        where = ("%s官方原文" % where_prov) if where_prov else "对应官方原文"
        decl = ("说明：目前可核实的公开资料暂缺%s，未找到能直接支撑该缺项的官方材料；"
                "以下相关部分主要依据通用培训资料（非官方）与公开信息，仅供参考，"
                "具体以当年官方通知为准。" % where)
        already = "未找到能直接支撑该缺项的官方材料" in t[:280]
        info["w15_draft_disclosed"] = already
        if not already:
            heads.append(decl)
            info["declarations"].append("W-15")
            info["w15_injected"] = True
            LOG.info("[%s] W-15b 官方缺口触发未披露 | 首稿未写固定缺口声明 → 终稿确定性补句",
                     rid or "-")
    # 通用培训资料（非官方）必须与本地口径分开标注；不能把全国通用内容
    # 附在「按北京口径」下当作北京本地结论（ADR-0100）。
    if any(is_training_source(e) for e in (evidence or [])) and t:
        _phony = ("非%s本地数据" % where_prov) if where_prov else "非本地数据"
        _ask = ("当年%s及目标院校官方目录/通知" % where_prov) if where_prov else "当地当年及目标院校官方目录/通知"
        if not ("通用培训资料（非官方）" in t[:300] and _phony in t):
            caveat = ("说明：以下涉及通用培训资料（非官方）的通用口径仅作参考，"
                      "%s，不用于该生的个人报考结论；"
                      "请以%s为准。" % (_phony, _ask))
            heads.append(caveat)
            info["declarations"].append("SOURCE")
    if heads:
        t = "\n\n".join(heads + ([t] if t else []))
    if info["internal_fixed"] or n or info["state_fixed"] or info["declarations"] or info["training_claims"]:
        LOG.info("[%s] ADR-0100 终稿后验 | 内部词=%d | 异制度句=%d | 状态句=%d | 培训口径标注=%d | 声明=%s | 旧届日期标注=%d | W-15 触发=%d/披露=%d/补句=%d",
                 rid or "-", info["internal_fixed"], info["mode_removed"],
                 info["state_fixed"], info["training_claims"],
                 ",".join(info["declarations"]) or "-", info["date_tags"],
                 int(info["w15_triggered"]), int(info["w15_draft_disclosed"]),
                 int(info["w15_injected"]))
    return t, info


# ── 3. 必答要点校验（G-18） ────────────────────────────────────────

def active_point_groups(intent_cfg, question):
    """挑出命中本题的要点组：组内 when 为空=总是生效，否则问题里出现任一 when 词才生效。"""
    groups = (intent_cfg or {}).get("point_groups") or []
    q = question or ""
    hit = []
    for g in groups:
        if not isinstance(g, dict) or not g.get("points"):
            continue
        when = [w for w in (g.get("when") or []) if w]
        if when and not any(w in q for w in when):
            continue
        hit.append(g)
    return hit


def check_points(intent_cfg, question, answer):
    """返回 (检查了几条, 缺失列表)。缺失项是 {"id","desc","group"}。"""
    gs = active_point_groups(intent_cfg, question)
    text = answer or ""
    checked, missing = 0, []
    for g in gs:
        for p in g.get("points") or []:
            if not isinstance(p, dict):
                continue
            # 要点级 when：同一组里有的点只适用于部分问法（如「求组合清单」不要求
            # 「适配谁」）。缺省则整组生效。
            pw = [w for w in (p.get("when") or []) if w]
            if pw and not any(w in (question or "") for w in pw):
                continue
            checked += 1
            words = [w for w in (p.get("match") or []) if w]
            if not words or any(w in text for w in words):
                continue
            missing.append({"id": p.get("id") or "", "desc": p.get("desc") or "",
                            "group": g.get("id") or ""})
    return checked, missing


def rewrite_prompt(question, answer, missing):
    """补写用的 messages：只补缺的要点，一句话一条，禁止重复已有内容。"""
    items = "\n".join("- %s" % (m["desc"] or m["id"]) for m in missing)
    sys_msg = (
        "你在给家长的回答做定点补齐。只输出补充内容，不要重复已回答的部分，"
        "不要写标题层级、不要写开场白、不要写「补充」二字以外的修饰。"
        "每一条缺失要点写一到两句，直接给结论与判断依据；没有把握的写「这条需要按当年官方口径核对」。"
        "不得编造数字、文号、网址。")
    user = ("家长的问题：%s\n\n已给出的回答：\n%s\n\n还缺这些要点：\n%s\n\n"
            "请逐条补齐，每条一行，以「- 」开头。" % (question, (answer or "")[:4000], items))
    return [{"role": "system", "content": sys_msg}, {"role": "user", "content": user}]


# ── 4. 长度裁剪（G-12 超长） ───────────────────────────────────────

_TAIL_HEADS = ("下一步可以问", "重要提醒", "给您的提醒", "先做一件事", "政策原文")


def _split_sections(text):
    """按二级标题切块 → (首段, [(标题行, 正文)...])。无二级标题时 rest 为空。"""
    parts = re.split(r"(?m)^(## .*)$", str(text or ""))
    blocks = []
    for i in range(1, len(parts), 2):
        blocks.append((parts[i], parts[i + 1] if i + 1 < len(parts) else ""))
    return parts[0], blocks


def insert_before_tail(text, block):
    """把一段新内容插在尾章（下一步可以问/重要提醒…）之前。

    尾章必须是全文最后几节：G-18 补写若直接 append，页面上的「下一步可以问」
    就不再是尾章，前端尾章识别与 G-12 裁剪的保尾逻辑都会跟着错位。
    末尾没有尾章时直接 append。
    """
    body = str(text or "")
    blk = str(block or "").strip()
    if not blk:
        return body
    head, rest = _split_sections(body)
    if not rest:
        return body.rstrip("\n") + "\n\n" + blk + "\n"
    i = len(rest)
    while i > 0 and any(k in rest[i - 1][0] for k in _TAIL_HEADS):
        i -= 1
    if i == len(rest):
        return body.rstrip("\n") + "\n\n" + blk + "\n"
    out = head + "".join(h + b for h, b in rest[:i])
    out = out.rstrip("\n") + "\n\n" + blk + "\n"
    out += "".join(h + b for h, b in rest[i:])
    return out


def trim_sections(text, limit, rid=None):
    """按小节边界裁到 limit 以内，尾章（下一步可以问/重要提醒）原样保留。

    超限时只留首段 + 按顺序尽量多的小节 + 全部尾章；裁掉的部分用一行说明
    交代（与项目「显式降级」一致，不静默丢）。不超限原样返回。
    """
    t = text or ""
    try:
        limit = int(limit or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0 or len(t) <= limit:
        return t, False
    parts = re.split(r"(?m)^(## .*)$", t)
    head, blocks = parts[0], []
    for i in range(1, len(parts), 2):
        blocks.append((parts[i], parts[i + 1] if i + 1 < len(parts) else ""))
    if not blocks:
        cut = t[:limit].rstrip()
        LOG.warning("[%s] G-12 超长裁剪 | %d 字→%d 字（无小节边界，硬截）", rid or "-", len(t), len(cut))
        return cut + "\n\n（篇幅所限，这里先讲到这里。）", True
    tail = [(h, b) for h, b in blocks if any(k in h for k in _TAIL_HEADS)]
    body = [(h, b) for h, b in blocks if not any(k in h for k in _TAIL_HEADS)]
    tail_len = sum(len(h) + len(b) for h, b in tail)
    budget = max(0, limit - len(head) - tail_len)
    kept = []
    for h, b in body:
        if len(h) + len(b) > budget:
            break
        kept.append((h, b))
        budget -= len(h) + len(b)
    out = head + "".join(h + b for h, b in kept)
    if len(kept) < len(body):
        out += "\n\n（篇幅所限，以上是核心部分；需要更细的展开可以说「展开讲」。）\n"
    out += "".join(h + b for h, b in tail)
    LOG.warning("[%s] G-12 超长裁剪 | %d 字→%d 字 | 保留 %d/%d 节 + 尾章 %d 节（上限 %d）",
                rid or "-", len(t), len(out), len(kept), len(body), len(tail), limit)
    return out, True
