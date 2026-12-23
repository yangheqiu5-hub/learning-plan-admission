# -*- coding: utf-8 -*-
"""文件级短名单（F2）：按问题从 data/kb_files.jsonl 里挑出该看的几份文件。

确定性规则版，不调用任何模型：
    短名单 = agent 范围内的文件 -> 规则打分（keys/title/path/scope/核心页）
             -> 取前 shortlist 份 -> 核心页一定补进来

为什么先选文件再取段：v9 的漏检（18 条金标 0 命中）多是「真文件在库里，但 30 段
候选池里没有它的段」。把范围先收到 ≤20 份文件，块的竞争面立刻小一个量级，
挑证模型看到的候选清单也带明确文件归属（可解释）。

对外只暴露四个符号：
    load_catalog(path=None) -> rows      读 JSONL（按 mtime 缓存）
    category_of(file_name) -> "C/P/D/I/?"  文件名 -> 类目（挑证的 spread 要用）
    shortlist(question, agent, cfg) -> [文件名] | None
                                          None = 不给短名单（空目录/命中不足），
                                          调用方回退 v9 的分类召回路径
    _grams(text) -> set                   中文 2-gram + 小写 ASCII 词/数字串

打分用目录表的五个字段：keys（标题切词，命中整词重）、title、path、heads（小标题）、
body_keys（正文 tf-idf 关键词）。另有一张同义词表 data/kb_alias.json：家长口语
（医生/程序员）在资料里写的是术语（医学类/信息传输），不映射就永远选不进短名单。

短名单与分类召回互斥（rag_search 里判断），因为两者是「收窄文件」和「全库按类
取样」两种相反的召回策略，同时下发会互相打架。
"""
import fnmatch
import json
import os
import re

import qclog

from core.config import ROOT

LOG = qclog.get("app")

# 目录表缓存：{path, mtime, rows, by_file}。进程内单份（实验只用一个目录表）。
_CATALOG = {"path": "", "mtime": None, "rows": [], "by_file": {}}

DEFAULT_CATALOG = "data/kb_files.jsonl"
DEFAULT_SHORTLIST = 20
DEFAULT_MIN_FILES = 6
# 2026-12-21 短名单质量闸（硬编码，标定依据见 qc_file_catalog_check.py）：
# 扣掉 W_CORE 核心页加分后，非核心文件最高分低于此值说明只有一两个泛词
# 偶然命中（如「注意力」两题最高分=2，靠「怎么/什么」凑数），短名单不可信，
# 回退 v9 分类召回/全范围检索。权重都不动（ADR-0027 不为过门调权重）。
MIN_SHORTLIST_SCORE = 3

# 打分权重（与 SPEC F2 的规则版一致；改这里等于改实验口径，别为过门调）
W_KEY = 5          # 一个 key 原样出现在问题里
W_KEY_MAX = 10     # 最多两个 key 计分
W_TITLE = 3        # 标题命中一个问题 2-gram
W_TITLE_MAX = 6    # 最多两个 gram 计分
W_PATH = 1         # 路径命中一个问题 2-gram
W_PATH_MAX = 3
W_SCOPE = 2        # 适用范围（如「北京」）出现在问题里
W_HEADS = 1        # 小标题命中一个问题 2-gram（小标题比文件名细）
W_HEADS_MAX = 2
W_BODY = 2         # 正文关键词命中（只在正文里出现的主题，如「校额到校」）
W_BODY_MAX = 4     # 最多 4 个词计分（上限 +8）：稀有词命中基本等于「这份文件就在讲这个」
W_CORE = 100       # 核心页（kb_core.json 或目录表 core=true）

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
# 纯功能字组成的 2-gram 不作检索词：「什么/是什/怎么/么样」这类只在口语里高频，
# 一放进匹配就会把「…为什么错.md」这种无关文件拉进短名单（2026-11-20 实测占了 8 个名额）
_STOP_CHARS = set("的了是在和与及就有也都而及其这那你们我他她它很不没为以对从到说会要可以什么怎")
# ASCII 词：字母/数字连写（文号里的 2014、2027 是文件最硬的识别特征，只收字母
# 会把「国发〔2014〕35号」这类题整体漏掉），长度 ≥2 才收
_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def _grams(text):
    """中文连续段取 2-gram；ASCII 词/数字串转小写。空问题返回空集合。"""
    s = str(text or "")
    out = set()
    for run in _CJK_RE.findall(s):
        for i in range(len(run) - 1):
            g = run[i:i + 2]
            if g[0] in _STOP_CHARS and g[1] in _STOP_CHARS:
                continue
            out.add(g)
    for w in _WORD_RE.findall(s):
        if len(w) >= 2:
            out.add(w.lower())
    return out


# 同义词表缓存（data/kb_alias.json，按 mtime 热加载；缺文件=不做同义词扩展）
_ALIAS = {"mtime": None, "groups": {}}
_ALIAS_PATH = os.path.join(ROOT, "data", "kb_alias.json")


def load_alias():
    """读同义词表；缺失/解析失败返回 {}（短名单退化为纯字面匹配，不报错）。"""
    try:
        mt = os.path.getmtime(_ALIAS_PATH)
    except OSError:
        return {}
    if _ALIAS["mtime"] == mt:
        return _ALIAS["groups"]
    try:
        with open(_ALIAS_PATH, encoding="utf-8") as f:
            decl = json.load(f)
        groups = {str(k): [str(x) for x in (v or []) if str(x).strip()]
                  for k, v in (decl.get("groups") or {}).items()
                  if not str(k).startswith("_")}
    except (OSError, ValueError, AttributeError) as exc:
        LOG.warning("同义词表读取失败（%s），按纯字面匹配：%s", _ALIAS_PATH, exc)
        return {}
    _ALIAS.update(mtime=mt, groups=groups)
    return groups


def _alias_terms(question):
    """问句里出现的口语词 -> 资料术语的 2-gram 集合（只取命中的组）。"""
    groups = load_alias()
    if not groups:
        return set()
    q = str(question or "")
    out = set()
    for say, terms in groups.items():
        if say and say in q:
            for t in terms:
                out |= _grams(t)
    return out


def _resolve(path):
    path = str(path or DEFAULT_CATALOG).replace("\\", "/")
    return path if os.path.isabs(path) else os.path.join(ROOT, path)


def load_catalog(path=None):
    """读文件级目录表（JSONL），按 mtime 缓存；缺失/解析失败返回 []。

    每行一个对象，字段见 tools/build_kb_files.py（file/rel/cat/title/keys/core…）。
    坏行跳过并记一条 warning，不让一行脏数据拖垮整张表。
    """
    full = _resolve(path)
    try:
        mt = os.path.getmtime(full)
    except OSError as exc:
        if _CATALOG["path"] != full or _CATALOG["rows"]:
            LOG.warning("文件目录表不存在（%s）：%s —— 文件级检索回退分类召回", full, exc)
        _CATALOG.update(path=full, mtime=None, rows=[], by_file={})
        return []
    if _CATALOG["path"] == full and _CATALOG["mtime"] == mt:
        return _CATALOG["rows"]
    rows, bad = [], 0
    try:
        with open(full, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if isinstance(r, dict) and r.get("file"):
                    rows.append(r)
                else:
                    bad += 1
    except OSError as exc:
        LOG.warning("文件目录表读取失败（%s）：%s —— 文件级检索回退分类召回", full, exc)
        return []
    by_file = {str(r["file"]).replace("\\", "/").rsplit("/", 1)[-1]: r for r in rows}
    if bad:
        LOG.warning("文件目录表有 %d 行无效，已跳过（%s）", bad, full)
    _CATALOG.update(path=full, mtime=mt, rows=rows, by_file=by_file)
    return rows


def category_of(file_name):
    """文件名 -> 类目（C/P/D/I）；目录表里没有就返回 "?"（挑证按未识别类处理）。"""
    name = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not name:
        return "?"
    if not _CATALOG["by_file"]:
        load_catalog()
    row = _CATALOG["by_file"].get(name)
    return str((row or {}).get("cat") or "?")


def rel_of(file_name):
    """文件名 -> rel 相对路径（目录表里没有返回空串）。

    用于按目录段判语料归属（如 升学政策/北京/01-东城区/… 判区），
    桥接证据的 title/file_name 常常不带路径，靠这张表兜底。
    """
    name = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not name:
        return ""
    if not _CATALOG["by_file"]:
        load_catalog()
    row = _CATALOG["by_file"].get(name)
    return str((row or {}).get("rel") or "")


def row_of(file_name):
    """文件名 -> 目录表行 dict（没有返回空 dict）。

    ADR-0100 评审：挑证/生成标注需要目录行里的结构化元数据
    （system_mode/training/scope/display_scope/source_tier），桥接证据
    不含这些字段时以目录表为准，避免运行时再从文件名猜制度。
    """
    name = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not name:
        return {}
    if not _CATALOG["by_file"]:
        load_catalog()
    row = _CATALOG["by_file"].get(name)
    return row if isinstance(row, dict) else {}


def _scope_globs(agent):
    """agent 的 kb_scope globs（含 shared）；None = 不过滤。

    agent 不在表里或值写 ["*"] 都表示「不限语料」——与桥接 _scope_table 的语义
    对齐（那边没有该 key 时按全量检索）。读不到映射表时也不过滤，只警告。
    """
    path = os.path.join(ROOT, "data", "kb_scope.json")
    try:
        with open(path, encoding="utf-8") as f:
            decl = json.load(f)
    except (OSError, ValueError) as exc:
        LOG.warning("kb_scope.json 读取失败，文件短名单不按 agent 过滤：%s", exc)
        return None
    agents = (decl or {}).get("agents") or {}
    pats = agents.get(str(agent or ""))
    if pats is None:
        return None
    pats = [str(p) for p in (pats if isinstance(pats, list) else []) if p]
    if "*" in pats:
        return None
    shared = [str(p) for p in ((decl or {}).get("shared") or []) if p]
    return shared + pats


def _score_row(row, question, qgrams, cores, aliasg=None):
    """单份文件的规则分：keys 命中 + 标题/路径/小标题/正文关键词 gram + 适用范围 + 核心页。"""
    name = str(row.get("file") or "")
    score = 0
    hit_keys = 0
    keys = [k for k in str(row.get("keys") or "").split("|") if k]
    for k in keys:
        if k in question:
            hit_keys += 1
            if hit_keys >= W_KEY_MAX // W_KEY:  # 最多两个 key 计分
                break
    score += hit_keys * W_KEY
    grams = qgrams | (aliasg or set())  # 同义词展开的词和原问题同等对待
    title_hits = sum(1 for g in grams if g in str(row.get("title") or ""))
    score += min(title_hits, W_TITLE_MAX // W_TITLE) * W_TITLE
    path_hits = sum(1 for g in grams if g in str(row.get("path") or ""))
    score += min(path_hits, W_PATH_MAX // W_PATH) * W_PATH
    heads_hits = sum(1 for g in grams if g in str(row.get("heads") or ""))
    score += min(heads_hits, W_HEADS_MAX // W_HEADS) * W_HEADS
    body_hits = sum(1 for g in grams if g in str(row.get("body_keys") or ""))
    score += min(body_hits, W_BODY_MAX // W_BODY) * W_BODY
    scope = str(row.get("scope") or "")
    if scope and scope in question:
        score += W_SCOPE
    if name in cores or row.get("core") is True:
        score += W_CORE
    return score


def shortlist(question, agent, cfg, stats=None):
    """规则短名单：返回文件名列表（含核心页）；None = 不给短名单，调用方回退。

    None 的五种情形：
      1) 目录表缺失/为空（load_catalog 返回空）；
      2) agent 范围内没有文件；
      3) 范围内分数>0 的文件少于 min_files（说明规则没认出这道题，别硬塞）；
      4) 扣掉核心页加分后，非核心命中为 0（名单完全靠核心页凑出来）；
      5) 非核心最高分低于 MIN_SHORTLIST_SCORE（只有泛词偶然命中，如注意力两题=2）。
    以及配置里 file_select 关着。
    4/5 是 2026-12-21 新增的质量闸：让弱短名单回退 v9，而不是硬发 6 个核心页。

    stats 若传入 dict，会写入本次打分的 rule_n / noncore_n / top_score / gate，供 E-11 记账：
      gate = ok | small-scope | catalog-empty | scope-empty |
             too-few-hits | core-only | weak-top（后三者为质量闸「弱命中回退」）。
    """
    fs = ((cfg or {}).get("rag") or {}).get("file_select") or {}
    if not fs.get("enabled"):
        return None
    rows = load_catalog(fs.get("catalog") or DEFAULT_CATALOG)
    if not rows:
        if isinstance(stats, dict):
            stats["gate"] = "catalog-empty"
        return None
    pats = _scope_globs(agent)
    if pats:
        rows = [r for r in rows
                if any(fnmatch.fnmatch(str(r.get("rel") or ""), p) for p in pats)]
        if not rows:
            if isinstance(stats, dict):
                stats["gate"] = "scope-empty"
            LOG.warning("文件短名单 | agent=%s 的 kb_scope 范围内没有任何文件，回退", agent or "-")
            return None
    from layers.rag import core_pages  # 放在函数内：rag 反向上依赖本模块，顶层会循环
    cores = set(core_pages(agent))
    question = str(question or "")
    try:
        need = int(fs.get("min_files") or DEFAULT_MIN_FILES)
        take = int(fs.get("shortlist") or DEFAULT_SHORTLIST)
    except (TypeError, ValueError):
        need, take = DEFAULT_MIN_FILES, DEFAULT_SHORTLIST
    need = max(1, min(need, len(rows)))
    if len(rows) <= need:
        # 该官语料本来就少（learning/talent 只有几份）：全给，别按分数筛掉；
        # 早退没有打分，noncore_n/top_score 不造假，记 None（E-11 日志打「-」）
        if isinstance(stats, dict):
            stats.update(rule_n=len(rows), noncore_n=None, top_score=None,
                         gate="small-scope")
        return [str(r["file"]) for r in rows]
    qgrams = _grams(question)
    aliasg = _alias_terms(question)
    scored = [(_score_row(r, question, qgrams, cores, aliasg), str(r["file"]), r) for r in rows]
    cands = [(s, f) for s, f, _r in scored if s > 0]
    # 非核心命中：扣掉 W_CORE 加分（核心页必进名单，不能当「规则认出了这道题」的证据）
    noncore = []
    for s, f, r in scored:
        base = s - (W_CORE if (f in cores or r.get("core") is True) else 0)
        if base > 0:
            noncore.append((base, f))
    noncore.sort(key=lambda x: (-x[0], x[1]))
    top_score = noncore[0][0] if noncore else 0
    if isinstance(stats, dict):
        stats.update(rule_n=len(cands), noncore_n=len(noncore), top_score=top_score)
    if len(cands) < need:
        if isinstance(stats, dict):
            stats["gate"] = "too-few-hits"
        LOG.info("文件短名单 | 分数>0 只有 %d 份（< min_files=%d），回退分类召回", len(cands), need)
        return None
    if not noncore:
        if isinstance(stats, dict):
            stats["gate"] = "core-only"
        LOG.info("文件短名单 | 非核心命中 0 份（全是核心页加分），回退分类召回")
        return None
    if top_score < MIN_SHORTLIST_SCORE:
        if isinstance(stats, dict):
            stats["gate"] = "weak-top"
        LOG.info("文件短名单 | 非核心最高分 %d 过低（< %d），回退分类召回",
                 top_score, MIN_SHORTLIST_SCORE)
        return None
    cands.sort(key=lambda x: (-x[0], x[1]))
    out = [f for _s, f in cands[:max(1, take)]]
    if isinstance(stats, dict):
        stats["gate"] = "ok"
    # 核心页一定进短名单（不占 shortlist 名额）：覆盖判定的「定义/定性/算例」页
    for c in sorted(cores):
        if c not in out:
            out.append(c)
    return out
