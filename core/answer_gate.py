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


def apply_scope(evidence, question, rid=None, question_mode=None):
    """E-14：按问题制度清洗证据 + 给每条补 `scope`，返回 (evidence, info)。

    info 记 dropped_lines / scoped_items / mismatch_items，供日志与测试读。
    """
    from core import child as child_mod
    mode = question_mode or child_mod.question_mode(question)
    info = {"mode": mode, "dropped_lines": 0, "scoped_items": 0, "mismatch_items": 0}
    for ev in evidence or []:
        sc = scope_of(ev.get("file_name") or ev.get("source") or "")
        if not sc:
            continue
        ev["scope"] = sc
        info["scoped_items"] += 1
        prov = _scope_province(sc)
        if prov and mode:
            # 该省自己走哪套制度，和本题问的制度比
            if child_mod.province_mode(prov) and child_mod.province_mode(prov) != mode:
                info["mismatch_items"] += 1
        if ev.get("content"):
            ev["content"], n = _strip_line_combo(ev["content"], mode, rid or "-")
            info["dropped_lines"] += n
    if info["scoped_items"]:
        LOG.info("[%s] E-14 制度口径 | 本题=%s | 带口径段=%d | 口径不符段=%d | 剔除组合行=%d",
                 rid or "-", mode or "-", info["scoped_items"],
                 info["mismatch_items"], info["dropped_lines"])
    return evidence, info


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
