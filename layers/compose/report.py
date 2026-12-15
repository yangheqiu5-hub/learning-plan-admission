# -*- coding: utf-8 -*-
"""合成 · 报告生成。

报告是答复的结构化版本：标题、章节、分阶段计划。
问诊版（ADR-0022）：整场对话 → 剧本九板块 Markdown，和问答共用证据，不重新检索。
直答版（ADR-0045）：direct 会话的报告 = 整场会话汇总，生成前按主题重新检索一轮；
缺的板块明示「本次对话未涉及」，不硬编。旧 JSON 版（build_report）已退役，仅留回滚代码。
"""
import json
import os
import re
import sys
import urllib.request

from core.child import child_brief
from core.llm import llm_complete, llm_ready
from layers.admission import find_score as _find_score, find_subjects as _find_subjects


# ── 目标院校附录（2026-12-14）──────────────────────────────────────────────
# 家长选了方向、报告把「这个方向学什么」讲清楚了，却答不出「有哪些大学、各自强在哪」
# （2026-12-13 验收反馈：物理学/生物学两个方向，报告只有高中各阶段规划）。高中生
# 的目标就是大学，所以报告尾部补一段**确定性**附录：学科名从对话里认，名单直接从
# 院校优势卡里抽，不经模型改写——名单是教育部第四轮学科评估与第二轮双一流的原文，
# 模型复述只会引入错校名。
_KB_FILES = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "data", "kb_files.jsonl")
_UNI_CACHE = {"mtime": -1.0, "map": {}}


def _uni_catalog():
    """院校优势卡：学科名 → 文件名（data/kb_files.jsonl，带 mtime 缓存）。"""
    try:
        mt = os.path.getmtime(_KB_FILES)
    except OSError:
        return {}
    if mt == _UNI_CACHE["mtime"]:
        return _UNI_CACHE["map"]
    out = {}
    try:
        with open(_KB_FILES, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or "院校优势" not in line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                path = str(row.get("path") or "")
                if ">" not in path:
                    continue
                subject = path.rsplit(">", 1)[-1].strip()
                if subject and subject not in ("使用说明", "数据口径与核实说明"):
                    out[subject] = str(row.get("file") or "")
    except OSError:
        return {}
    _UNI_CACHE["mtime"] = mt
    _UNI_CACHE["map"] = out
    return out


# 「方向」语境词：学科名只在家长这句话里说到方向时才算他选的方向，
# 否则「数学要求高」「物理化学都要选」这类顺带一提会把名单一起拉进来。
_DIR_WORDS = re.compile(
    r"方向|学科|专业|想往|想学|想走|考虑|报考|报什么|读|发展|倾向|喜欢|感兴趣|适合"
    r"|研究人员|工程师|干什么|做什么|职业|岗位|从业|就业|前景|出路")


def _match_subjects(messages, catalog, limit=3):
    """家长点到的学科（长名优先，避免「生物医学工程」被「生物」抢走）。

    只看**家长**说的话，且学科名附近要有方向语境词：顾问回答里的「数学要求高」
    不算家长选的方向（2026-12-14 实测：只按字面匹配会把数学的名单一起拉进来）。
    """
    said = "\n".join(str(m.get("content") or "") for m in (messages or [])
                     if isinstance(m, dict) and m.get("role") == "user")

    def _occurs(name):
        pos = said.find(name)
        while pos >= 0:
            window = said[max(0, pos - 15):pos + len(name) + 15]
            if _DIR_WORDS.search(window):
                return pos
            pos = said.find(name, pos + 1)
        return -1

    hits = []
    for subject in sorted(catalog, key=len, reverse=True):
        if len(subject) < 2:
            continue
        pos = _occurs(subject)
        if pos < 0:
            # 家长口语里常省掉「学」（想往物理和生物方向发展）：短名只在没有更长的
            # 学科名压着它时才算，否则「生物医学工程」会被当成「生物学」。
            stem = subject[:-1] if subject.endswith("学") and len(subject) > 2 else ""
            if not stem or any(stem in s and s != subject and s in said for s in catalog):
                continue
            pos = _occurs(stem)
        if pos < 0:
            continue
        if any(subject in h or h in subject for h in hits):
            continue
        hits.append(subject)
        if len(hits) >= limit:
            break
    return hits


def _parse_roster(text):
    """从学科卡正文里抽 A+/A/A- 与双一流名单、参评规模。抽不到就是空串，不猜。"""
    lines = [l.strip() for l in str(text or "").splitlines()]
    res = {"A+": "", "A": "", "A-": "", "双一流": "", "参评": ""}
    i = 0
    while i < len(lines):
        line = lines[i]
        # 块首的标题常被入库信封压住（「【正文】### 双一流建设学科高校…」），先剥信封
        head = re.sub(r"^#{0,4}\s*", "", re.sub(r"^【[^】]{1,6}】\s*", "", line))
        tier = ""
        if re.match(r"^A\+\s*高校$", head):
            tier = "A+"
        elif re.match(r"^A-\s*高校$", head):
            tier = "A-"
        elif re.match(r"^A\s+高校$", head):
            tier = "A"
        elif head.startswith("双一流建设学科高校"):
            tier = "双一流"
        if tier:
            buf, j = [], i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt:
                    if buf:
                        break
                    j += 1
                    continue
                if nxt.startswith("#") or nxt.startswith("【") or nxt.startswith(">"):
                    break
                if nxt.startswith("下列高校"):
                    j += 1
                    continue
                buf.append(nxt)
                j += 1
            if buf and not res[tier]:
                res[tier] = "".join(buf).strip()
            i = j
            continue
        m = re.search(r"第四轮「[^」]+」全国参评高校共\s*(\d+)\s*所", line)
        if m and not res["参评"]:
            res["参评"] = m.group(1)
        i += 1
    return res


def _fetch_card(cfg, file_name, subject):
    """按文件把这张学科卡整份取回来（桥接文件级检索，不挑证、不限段）。"""
    from layers.rag import open_bridge
    rag = cfg.get("rag") or {}
    url = rag.get("url")
    if not rag.get("enabled") or not url or not file_name:
        return []
    payload = {"query": "%s 学科优势 A+ 高校 双一流" % subject, "files": [file_name],
               "top_k": 6, "per_doc_cap": 6, "quota": False, "skip_coverage": True}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        with open_bridge(req, timeout=float(rag.get("timeout") or 30)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 附录失败绝不影响报告正文
        sys.stderr.write("[report] 院校附录取卡失败（%s）：%s\n" % (file_name, exc))
        return []
    return [str(it.get("content") or "") for it in (data.get("items") or [])]


_UNI_MAP_PATH = os.path.join(os.path.dirname(_KB_FILES), "uni_map.json")
_UNI_MAJOR_CACHE = {"mtime": -1.0, "map": {}, "spoken": {}, "jobs": {}}
# 职业语境词：职业名/别名只在家长说到「当/做/从事」时才算方向。
# 「孩子想当医生」算；「医生说要注意视力」不算（ADR-0079 缺口②）。
_JOB_WORDS = re.compile(r"想当|想做|想干|想成为|想学|想读|从事|成为|当作|当|职业|工作|就业"
                        r"|学|读|考|报|干|做")


def _uni_tables():
    """(专业类→学科, 家长口语→学科, 职业名→专业类)，data/uni_map.json，mtime 缓存。"""
    try:
        mt = os.path.getmtime(_UNI_MAP_PATH)
    except OSError:
        return {}, {}, {}
    if mt == _UNI_MAJOR_CACHE["mtime"]:
        return (_UNI_MAJOR_CACHE["map"], _UNI_MAJOR_CACHE["spoken"],
                _UNI_MAJOR_CACHE["jobs"])
    try:
        with open(_UNI_MAP_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        mp = {str(k): [str(x) for x in (v or [])] for k, v in (data.get("map") or {}).items()}
        sp = {str(k): [str(x) for x in (v or [])] for k, v in (data.get("spoken") or {}).items()}
        jb = {str(k): [str(x) for x in (v or [])] for k, v in (data.get("jobs") or {}).items()}
    except (OSError, ValueError):
        return {}, {}, {}
    _UNI_MAJOR_CACHE["mtime"] = mt
    _UNI_MAJOR_CACHE["map"] = mp
    _UNI_MAJOR_CACHE["spoken"] = sp
    _UNI_MAJOR_CACHE["jobs"] = jb
    return mp, sp, jb


def _has_context(text, name):
    """这个词附近有没有「想当/学/做/从事」之类的语境词（±15 字）。"""
    pos = text.find(name)
    while pos >= 0:
        window = text[max(0, pos - 15):pos + len(name) + 15]
        if _JOB_WORDS.search(window):
            return True
        pos = text.find(name, pos + 1)
    return False


def _subjects_from_job(messages, catalog, limit=3):
    """家长提到的是职业（想当医生/做金融）时，经「职业 → 专业类 → 一级学科」落到院校卡。

    返回 (学科列表, 说明句)；认不出返回 ([], "")——职业没有专业映射（军队院校等）
    或映射到的学科没有院校卡时，宁可不列，不猜。只看家长的话 + 职业语境词。
    """
    from layers import occupation
    said = "\n".join(str(m.get("content") or "") for m in (messages or [])
                     if isinstance(m, dict) and m.get("role") == "user")
    if not said.strip() or not catalog:
        return [], "", ""
    major_map, spoken, job_table = _uni_tables()
    # ① 口语/职业名合并排序、取最长命中：「农业技术员」优先于「农业」，
    #    「想当医生」走口语表（职业字典里「医生」会同时带出口腔医学类）。
    cands = [(t, "spoken") for t in spoken] + [(t, "job") for t in job_table]
    cands.sort(key=lambda x: len(x[0]), reverse=True)
    for term, kind in cands:
        if not _has_context(said, term):
            continue
        if kind == "spoken":
            subs = [s for s in spoken[term] if s in catalog][:limit]
            if subs:
                return subs, "家长提到「%s」，以下按%s列院校。" % (term, "、".join(subs)), ""
            continue
        majors = job_table[term]
        subs = []
        for m in majors:
            for s in major_map.get(m, []):
                if s in catalog and s not in subs:
                    subs.append(s)
        if subs:
            return subs[:limit], "家长提到「%s」，对应本科专业类「%s」，以下按%s列院校。" % (
                term, "、".join(majors), "、".join(subs[:limit])), ""
        return [], "", ("家长提到「%s」，对应本科专业类「%s」；该学科教育部第四轮评估未覆盖"
                        "（2016 年评估时未设点或未参评），暂无官方院校学科明细，"
                        "报考以相关院校当年招生章程为准。" % (term, "、".join(majors)))
    # ② 职业名/别名 → 专业类 → 学科（口语表没覆盖的职业走这条）
    try:
        occupation.load()
    except Exception:  # noqa: BLE001 - 职业字典坏了不影响报告其它板块
        return [], "", ""
    st = occupation.STATE or {}
    cands = {}
    for rec in (st.get("jobs") or []):
        name = str(rec.get("name") or "")
        if len(name) >= 2:
            cands.setdefault(name, []).append(rec.get("code"))
    for k, codes in (st.get("alias") or {}).items():
        k = str(k or "")
        if len(k) >= 2:
            cands.setdefault(k, []).extend(codes or [])
    hit = ""
    for name in sorted(cands, key=len, reverse=True):
        if _has_context(said, name):
            hit = name
            break
    if not hit:
        return [], "", ""
    majors = []
    for code in (cands.get(hit) or [])[:4]:
        mj, _sel = occupation.major_of(code)
        for m in mj:
            if m and m not in majors:
                majors.append(m)
    subjects = []
    for m in majors:
        for s in major_map.get(m, []):
            if s in catalog and s not in subjects:
                subjects.append(s)
    if not subjects:
        return [], "", ""
    note = "家长提到「%s」，对应本科专业类「%s」，以下按%s列院校。" % (
        hit, "、".join(majors[:2]), "、".join(subjects[:limit]))
    return subjects[:limit], note, ""


def school_section(cfg, child, messages, limit=3):
    """「目标院校与学科优势」板块正文（2026-12-14，固定板块）；不适用返回空串。

    只在孩子目标是大学（高中）时出：初中阶段的目标校是高中，我们没有高中校语料。
    有方向 → 学科档位表（确定性抽取，不经模型改写）；没方向 → 空板声明 + 怎么补。
    家长说的是职业（想当医生）时经「职业 → 专业类 → 一级学科」落到院校卡。
    会话里给了分数（「这次考了 620 分」）时再补一段按**位次**比对的冲/稳/保（ADR-0080）。
    """
    from core.child import plan_target
    transcript = "\n".join(
        str(m.get("content") or "") for m in (messages or [])
        if isinstance(m, dict) and m.get("role") in ("user", "assistant"))
    if not transcript.strip():
        return ""
    if (plan_target(transcript, child) or {}).get("span") != "高中":
        return ""
    catalog = _uni_catalog()
    subjects = _match_subjects(messages, catalog, limit) if catalog else []
    note, gap = "", ""
    if not subjects:
        subjects, note, gap = _subjects_from_job(messages, catalog, limit)
        if gap:
            subjects = []
    # 按分数（位次）的冲/稳/保：会话里给了总分才出（ADR-0080）
    pick_md = ""
    score = _find_score(messages)
    if score:
        from layers import admission
        prov = str((child or {}).get("province") or "").strip()
        doc = admission.load(prov) if prov else None
        if doc:
            last_q = next((str(m.get("content") or "") for m in reversed(messages or [])
                           if isinstance(m, dict) and m.get("role") == "user"), "")
            pick_md = admission.format_pick(
                admission.pick(doc, score, _find_subjects(messages),
                               major=admission.detect_major(last_q)), doc)
        elif prov:
            pick_md = ("本次只收录了 %s 的录取数据，%s 的投档线还没收，"
                       "列不出按分数（%d 分）的院校参考。"
                       % (admission.covered_provinces(), prov, score))
    parts = []
    if gap:
        parts.append(gap)
    elif not subjects and not pick_md:
        parts.append("本次对话没有涉及具体学科方向，暂时列不出对应院校。孩子已有倾向的学科"
                     "（如「想学生物」）或职业（如「想当医生」）时补一句，下一份报告就会把"
                     "该学科的院校档位带出来。")
    blocks, used = [], []
    for subject in subjects:
        chunks = _fetch_card(cfg, catalog.get(subject), subject)
        if not chunks:
            continue
        roster = _parse_roster("\n".join(chunks))
        if not (roster["A+"] or roster["A"] or roster["A-"]):
            continue
        rows = ["### %s" % subject]
        if roster["参评"]:
            rows.append("第四轮学科评估全国参评高校 %s 所。" % roster["参评"])
        rows.append("")
        rows.append("| 档位 | 高校 |")
        rows.append("|---|---|")
        for tier in ("A+", "A", "A-"):
            if roster[tier]:
                rows.append("| %s | %s |" % (tier, roster[tier]))
        if roster["双一流"]:
            rows.append("")
            rows.append("第二轮“双一流”把%s列为建设学科的高校：%s" % (subject, roster["双一流"]))
        blocks.append("\n".join(rows))
        used.append(subject)
    if blocks:
        head = ["以下名单直接取自院校学科优势卡，不做改写：档位来自教育部第四轮学科评估"
                "（2017 年公布），建设学科来自第二轮“双一流”名单（2022 年）。"
                "档位是学科实力，不等于录取分数——同一档里各校录取分可能差很多；"
                "第五轮评估结果官方未公开发布，报考以目标高校当年公布的招生专业目录为准。"]
        if note:
            head.append(note)
        head.append("")
        parts.append("\n\n".join(head + blocks))
    if pick_md:
        parts.append(pick_md)
    return "\n\n".join(parts)


def career_chain_section(cfg, child, messages):
    """「选科与专业就业关联提醒」固定块正文（ADR-0086）；非高中/关闭返回空串。"""
    c = ((cfg.get("intent") or {}).get("career_chain") or {})
    if not isinstance(c, dict) or not c.get("enabled", True):
        return ""
    text = str(c.get("report_text") or "").strip()
    if not text:
        return ""
    from core.child import plan_target
    transcript = "\n".join(
        str(m.get("content") or "") for m in (messages or [])
        if isinstance(m, dict) and m.get("role") in ("user", "assistant"))
    if not transcript.strip():
        return ""
    span = str(c.get("report_span") or "高中")
    if (plan_target(transcript, child) or {}).get("span") != span:
        return ""
    return text


# 板块标题是「## 五、阶段执行规划」这种中文序号形态；插入后要把后面的板块顺延。
_CN_NUM = "一二三四五六七八九十"
_BLOCK_HEAD = re.compile(r"^#{1,3}\s*\**\s*(十|[一二三四五六七八九])\s*[、.]\s*\**\s*(.+?)\s*$", re.M)


def _cn_val(ch):
    return _CN_NUM.index(ch) + 1


def _cn_str(n):
    if n <= 10:
        return _CN_NUM[n - 1]
    if n < 20:
        return "十" + _CN_NUM[n - 11]
    return _CN_NUM[n // 10 - 1] + "十" + (_CN_NUM[n % 10 - 1] if n % 10 else "")


def insert_school_block(md, body, title="目标院校与学科优势", after="阶段执行规划"):
    """把「目标院校与学科优势」插到「阶段执行规划」之后，后面的板块编号顺延。

    九板块由模型写，这一块由代码注入（名单确定性，不经模型改写）：按板块名定位，
    插不进去就追加在末尾（「附：」，不丢内容）。返回 (正文, 是否插进板块序列)。
    """
    md = str(md or "").rstrip()
    body = str(body or "").strip()
    if not body:
        return md, False
    heads = list(_BLOCK_HEAD.finditer(md))
    if not heads:
        return md + "\n\n## 附：%s\n\n%s" % (title, body), False
    idx = next((i for i, h in enumerate(heads) if after in h.group(2)), None)
    if idx is None:
        idx = len(heads) - 1
    nxt = heads[idx + 1] if idx + 1 < len(heads) else None
    new_num = _cn_val(nxt.group(1)) if nxt else _cn_val(heads[idx].group(1)) + 1
    pos = nxt.start() if nxt else len(md)
    out = md
    # 从后往前改编号：插入点之后的板块整体 +1（九→十），前面的位置不受影响
    for h in reversed(heads[idx + 1:]):
        line = re.sub(r"([一二三四五六七八九十])\s*([、.])",
                      lambda m: _cn_str(_cn_val(m.group(1)) + 1) + m.group(2),
                      h.group(0), count=1)
        out = out[:h.start()] + line + out[h.end():]
    block = "## %s、%s\n\n%s\n\n" % (_cn_str(new_num), title, body)
    return out[:pos].rstrip() + "\n\n" + block + out[pos:].lstrip("\n"), True

def build_report(question, agent, child, slots, evidence, gate, kind, cfg):
    brief = {k: v for k, v in child.items() if k not in ("id", "learned")}
    if llm_ready(cfg):
        try:
            out = llm_complete(
                cfg,
                [
                    {
                        "role": "system",
                        "content": "你是学业规划报告撰写器。只输出 JSON，不要 markdown 代码块。结构："
                        "{\"title\":\"\",\"summary\":\"\",\"sections\":[{\"heading\":\"\",\"body\":\"\"}],"
                        "\"plan\":[{\"phase\":\"\",\"focus\":\"\",\"actions\":\"\"}],\"first_step\":\"\"}",
                    },
                    {
                        "role": "user",
                        "content": "孩子档案：%s\n家长问题：%s\n已知信息：%s\n参考资料：%s\n"
                        "请生成一份可交付的规划建议书：现状判断、目标设定、分阶段行动（3—4 个阶段）、依据说明。"
                        % (json.dumps(brief, ensure_ascii=False), question, json.dumps(slots, ensure_ascii=False),
                           json.dumps([{"t": e["title"], "c": e["content"][:200]} for e in evidence], ensure_ascii=False)),
                    },
                ],
                max_tokens=1600,
            )
            m = re.search(r"\{[\s\S]*\}", out or "")
            if m:
                data = json.loads(m.group(0))
                data["evidence"] = evidence
                data["gate"] = gate
                data["agent"] = (agent.get("display_name") or agent["name"])
                data["child_brief"] = child_brief(child)
                return data
        except Exception as exc:
            sys.stderr.write("[report] 模型生成失败：%s\n" % exc)

    return {
        "title": "%s 学业规划建议书" % (child.get("name") or "孩子"),
        "summary": "本报告基于当前档案信息与本地资料生成，聚焦一个核心问题，给出可执行的分阶段安排。",
        "sections": [
            {"heading": "一、现状判断", "body": "当前档案信息为：%s。本次聚焦问题：%s。已知信息：%s。" % (child_brief(child), question, "；".join("%s=%s" % (k, v) for k, v in slots.items()) or "无额外补充")},
            {"heading": "二、目标设定", "body": "短期（1 个月内）建立可观察的行为基线；中期（1 学期）形成稳定习惯；长期（1 学年）看到可验证的产出。"},
            {"heading": "三、判断依据", "body": "本报告引用 %d 条资料，均标注来源与发布年份。未标注年份的资料仅作方法参考，不作为事实依据。" % len(evidence)},
        ],
        "plan": [
            {"phase": "第 1—2 周", "focus": "建立基线", "actions": "连续记录 5 天的关键数据，不做任何干预，先看清现状。"},
            {"phase": "第 3—6 周", "focus": "单点干预", "actions": "只改一个变量（任务切分或启动动作），每周复盘一次。"},
            {"phase": "第 7—12 周", "focus": "固化与扩展", "actions": "把有效的做法固化为固定流程，再叠加第二个变量。"},
        ],
        "first_step": "今晚用 5 分钟记下一条基线数据。",
        "evidence": evidence,
        "gate": gate,
        "agent": (agent.get("display_name") or agent["name"]),
        "child_brief": child_brief(child),
    }


def build_report_consult(cfg, agent, child, question, messages, evidence, gate, kind, slots=None,
                        intent=None):
    """问诊版九板块报告（ADR-0022）：整场对话 → 剧本「第二层 · 规划报告」→ Markdown 详版。

    与旧版 JSON 报告（build_report）并存：问诊官走这条，其余官照旧。
    按钮式一次性调用，失败给占位说明——不编内容，对话记录不丢。
    """
    from layers.compose.prompt import profile_facts
    from layers.intake.consult import load_playbook
    playbook = load_playbook(agent) or (
        "你是学业规划报告撰写器，按九个板块输出可存档的完整规划报告。")
    transcript = "\n\n".join(
        "%s：%s" % ("家长" if m.get("role") == "user" else "顾问", str(m.get("content") or "").strip())
        for m in (messages or [])
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
        and str(m.get("content") or "").strip())
    parts = [playbook]
    if intent:
        # P2（2026-11-28）首轮主诉类型锚：给报告撰写器定调，避免把概念/事实题写成方案报告
        parts.append("本场对话主诉类型：%s %s" % (intent.get("id"), intent.get("name")))
    parts.append("【孩子档案】\n%s" % profile_facts(child))
    if slots:
        parts.append("已知信息：%s" % json.dumps(slots, ensure_ascii=False))
    if evidence:
        parts.append("参考资料（涉及政策/条件/专业选科要求时句末标 [编号]；"
                     "只有带「官方原文」链接的资料才标号，资料没有官方原文链接时不许写任何编号）：\n" + "\n\n".join(
            "[%d] %s\n%s" % (e["id"], e["title"], (e.get("content") or "")[:600])
            for e in evidence))
    task = ("【报告任务】以下是您与家长的完整问诊对话记录。请按剧本中「两层输出」里"
            "「第二层 · 规划报告」的九板块格式，输出完整的规划报告：直接从第一块标题"
            "「## 一、」开始，不复述对话、不解释格式。\n\n===== 对话记录 =====\n%s"
            % (transcript or "（无对话记录）"))
    try:
        out = llm_complete(cfg, [
            {"role": "system", "content": "\n\n".join(parts)},
            {"role": "user", "content": task},
        ], max_tokens=8000)
    except Exception as exc:
        sys.stderr.write("[report] 问诊报告生成失败：%s\n" % exc)
        out = ""
    md = (out or "").strip()
    if not md:
        md = ("## 一、本次沟通小结\n\n（报告生成失败：模型服务未返回内容。"
              "请稍后重新点「生成规划报告」；对话记录仍在，不会丢失。）")
    return {
        "title": "规划报告 · %s" % ((question or "")[:24] or (child.get("name") or "孩子")),
        "md_body": md,
        "evidence": evidence,
        "gate": gate,
        "agent": (agent.get("display_name") or agent["name"]),
        "child_brief": child_brief(child),
        "format": "consult",
    }


# ── 直答版报告链（ADR-0045）──────────────────────────────────────────

# 九个板块名（与问诊剧本「第二层 · 规划报告」一致，ADR-0045 报告只留这一个形态）
REPORT_BLOCKS = ["本次沟通小结", "孩子画像", "问题逐项诊断与建议", "家长疑问回应",
                 "阶段执行规划", "作息安排建议", "推荐资源清单", "后续跟进与复盘", "综合建议"]

# 九板块公共骨架：非问诊官专家没有剧本，用它兜底（问诊官优先用自己的剧本）。
# 红线是 ADR-0036 的红线迁移硬门——direct 报告不经剧本，红线写死在骨架里。
DEFAULT_REPORT_PLAYBOOK = """你是学业规划报告撰写器，为一场家长咨询对话生成可存档的九板块规划报告。

## 九个板块（标题固定，从「## 一、」开始逐块输出）

一、本次沟通小结——这场对话谈了什么、定了什么；
二、孩子画像——档案与对话里能确认的现状（年级、强弱项、已有安排），没有的不脑补；
三、问题逐项诊断与建议——对话里每个问题一条：结论 + 依据 + 建议动作；
四、家长疑问回应——家长问过但对话里没答透的，给简短回应；
五、阶段执行规划——按时间排的行动安排，每阶段带复查点；
六、作息安排建议——可落地的日常安排，给频率与时长；
七、推荐资源清单——只推荐对话里提过或资料里有的，给具体名字和一句用法；没有就写没有；
八、后续跟进与复盘——多久回头看一次、看什么指标、没进展怎么调整；
九、综合建议——三句话以内收口，含第一件要做的事。

## 红线（每一条都不可违反）

- 涉发育、专注力的表现只给「出现什么情况、挂哪个科」的触发条件，不给诊断、不吓人；
- 没把握的数字一律不写；区间性判断也要有依据，没有依据就跳过这一条，不要写「这一项我没有可靠来源」来交代；
- 不给孩子贴标签（普通、笨、没天赋），不承诺提分或见效时间；
- 档案和对话没提的信息不脑补；
- 涉及选科、专业、职业或就业方向时，在相关板块自然点明「选科→专业报考资格→就业」关联：目标专业有选科要求时明说「高中不选对应科目，高考就报不了这个专业，将来想走这个行业就少了主通道」；不限选科的专业不编门槛，只点明专业与就业的关系；系统会在「阶段执行规划」后固定注入「选科与专业就业关联提醒」块，不要逐字复述该块。
"""


def report_cfg(cfg):
    """直答版报告链的配置（ADR-0045），全部带兜底默认。"""
    r = (cfg.get("intent") or {}).get("report") or {}
    return {
        "ask_per_round": max(0, int(r.get("ask_per_round") or 3)),
        "ask_rounds": max(0, int(r.get("ask_rounds") or 2)),
        "retrieval": bool(r.get("retrieval", True)),
        "retrieve_k": max(1, int(r.get("retrieve_k") or 6)),
        "gap_note": r.get("gap_note") or "本次对话未涉及，如需补充请继续提问",
    }


def plan_report(cfg, agent, child, question, messages, report_round=0, slots=None):
    """报告盘点（ADR-0045）：整场对话 → 主题 + 九板块覆盖 + 硬缺口补问，一次模型调用。

    条数纪律由代码硬卡（结构由代码数，不信提示词）：一轮最多 ask_per_round 条、
    总共最多 ask_rounds 轮（到顶不再出补问）；主题判不出按主话题兜底。
    输出失败不挡生成：asks 给空数组，缺的板块由报告侧缺板明示兜底。
    返回 covered/empty 供前端弹「要不要补齐」：纯知识题往往只有 1—2 块有信息，
    一次问 6 条会变成盘问，把决定权交给家长。
    """
    rc = report_cfg(cfg)
    from layers.compose.prompt import profile_facts
    transcript = "\n\n".join(
        "%s：%s" % ("家长" if m.get("role") == "user" else "顾问", str(m.get("content") or "").strip())
        for m in (messages or [])
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
        and str(m.get("content") or "").strip())
    topic = (question or "").strip()
    asks, covered, empty = [], [], []
    if llm_ready(cfg) and report_round < rc["ask_rounds"] and transcript:
        sys_p = ("你是学业规划的报告盘点官。下面给你一场家长咨询的完整对话记录，"
                 "要为它生成九板块规划报告，先盘点：这场对话的主题是什么、九个板块里"
                 "哪些已经有信息、哪些完全空着、哪些是硬缺口。\n\n九个板块：%s。\n\n【盘点纪律】\n"
                 "- covered=对话或档案里已经有信息的板块名；empty=完全没信息的板块名；\n"
                 "- 只把「不补就写不出这一板块」的缺口当缺口：对话里说过的、档案里有的，一律不算；\n"
                 "- 每条缺口给一个家长能直接答的短问题，并给推荐答案（家长说「按推荐」即可）；\n"
                 "- 没有硬缺口就给空数组，不凑数；\n"
                 "- 主题一句话，概括这场对话主要围绕什么。\n\n"
                 "只输出 JSON，不要 markdown 代码块："
                 "{\"topic\":\"\",\"covered\":[],\"empty\":[],"
                 "\"asks\":[{\"label\":\"\",\"why\":\"缺哪块写不出\",\"rec\":\"\"}]}。"
                 % "、".join("%s%s" % (cn, nm) for cn, nm in
                             zip("一二三四五六七八九", REPORT_BLOCKS)))
        usr_p = ("【孩子档案】\n%s\n\n已知信息：%s\n\n===== 对话记录 =====\n%s"
                 % (profile_facts(child),
                    json.dumps(slots or {}, ensure_ascii=False) if slots else "无",
                    transcript))
        try:
            out = llm_complete(cfg, [{"role": "system", "content": sys_p},
                                     {"role": "user", "content": usr_p}], max_tokens=1600)
            m = re.search(r"\{[\s\S]*\}", out or "")
            if m:
                data = json.loads(m.group(0))
                topic = str(data.get("topic") or "").strip()[:40] or topic
                # 板块名只认九板块里的合法名（模型偶尔改写名字，别把脏数据带到前端）
                valid = set(REPORT_BLOCKS)
                covered = [str(x).strip() for x in (data.get("covered") or []) if str(x).strip() in valid]
                empty = [str(x).strip() for x in (data.get("empty") or []) if str(x).strip() in valid]
                # 既没说覆盖也没说空 → 按空处理（宁可多报缺口，不漏）
                known = set(covered) | set(empty)
                empty += [nm for nm in REPORT_BLOCKS if nm not in known]
                raw = data.get("asks") or []
                for a in raw:
                    if not isinstance(a, dict):
                        continue
                    label = str(a.get("label") or "").strip()
                    if not label:
                        continue
                    asks.append({"label": label[:60],
                                 "why": str(a.get("why") or "").strip()[:60],
                                 "rec": str(a.get("rec") or "").strip()[:40]})
                    if len(asks) >= rc["ask_per_round"]:
                        break
        except Exception as exc:
            sys.stderr.write("[report] 报告盘点失败：%s\n" % exc)
    # 高中且对话里没点到学科方向 → 代码补一条方向缺口，并排在补问第一位。
    # 为什么由代码补：12-11 家长根本没问大学，模型盘点点不出「方向」这种缺口，
    # 报告里的「目标院校与学科优势」就只能空着（结构由代码管，不指望模型自觉）。
    # 模型自己问到方向（「有没有倾向」）就不重复问；模型把名额占满时挤掉最后一条。
    if report_round == 0:
        from core.child import plan_target
        if ((plan_target(question or "", child) or {}).get("span") == "高中"
                and not _match_subjects(messages, _uni_catalog())
                and not any(re.search(r"方向|学科|专业|倾向", a["label"]) for a in asks)):
            asks.insert(0, {"label": "孩子有倾向的学科方向吗？",
                            "why": "「目标院校与学科优势」要有方向才能列出院校",
                            "rec": "暂时没有明确方向"})
            del asks[rc["ask_per_round"]:]
    return {"topic": topic, "asks": asks, "round": report_round + 1,
            "covered": covered, "empty": empty}


def build_report_direct(cfg, agent, child, question, messages, evidence, gate, kind,
                        topic=None, slots=None):
    """直答版九板块报告（ADR-0045）：整场会话汇总 + 重检索证据 + 缺板明示。

    与问诊版共用九板块形态；剧本优先（问诊官用自己的剧本），非问诊官用公共骨架。
    重检索由调用方（server.py /api/report）完成并把结果经 evidence 传入——
    桥接降级（mock）时调用方会回退会话证据，这里不再二次兜底。
    缺板纪律在任务段里通用化：对话和资料都没覆盖的板块保留标题、正文写 gap_note。
    """
    rc = report_cfg(cfg)
    from layers.compose.prompt import profile_facts
    from layers.intake.consult import load_playbook
    playbook = load_playbook(agent) or DEFAULT_REPORT_PLAYBOOK
    transcript = "\n\n".join(
        "%s：%s" % ("家长" if m.get("role") == "user" else "顾问", str(m.get("content") or "").strip())
        for m in (messages or [])
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
        and str(m.get("content") or "").strip())
    parts = [playbook]
    if agent.get("persona"):
        parts.append("【你的专家身份】%s——诊断与建议按这个视角写。" % agent["persona"])
    parts.append("【孩子档案】\n%s" % profile_facts(child))
    if slots:
        parts.append("已知信息：%s" % json.dumps(slots, ensure_ascii=False))
    if evidence:
        parts.append("参考资料（涉及政策/条件/费用时句末标 [编号]；只有带「官方原文」链接的"
                     "资料才标号，资料没有官方原文链接时不许写任何编号；没把握的"
                     "数字一律不写，也不要写「我没有可靠来源」来交代）：\n" + "\n\n".join(
            "[%d] %s\n%s" % (e["id"], e["title"], (e.get("content") or "")[:600])
            for e in evidence))
    task = ("【报告任务】以下是您与家长的完整对话记录，主题：%s。请按九板块格式输出"
            "完整的规划报告：直接从「## 一、」开始，不复述对话、不解释格式；"
            "对话和资料都没覆盖的板块照常保留标题，正文写「%s」。"
            "\n\n===== 对话记录 =====\n%s"
            % (topic or (question or "").strip()[:24] or "学业规划", rc["gap_note"],
               transcript or "（无对话记录）"))
    try:
        out = llm_complete(cfg, [
            {"role": "system", "content": "\n\n".join(parts)},
            {"role": "user", "content": task},
        ], max_tokens=8000)
    except Exception as exc:
        sys.stderr.write("[report] 直答报告生成失败：%s\n" % exc)
        out = ""
    md = (out or "").strip()
    if not md:
        md = ("## 一、本次沟通小结\n\n（报告生成失败：模型服务未返回内容。"
              "请稍后重新点「生成报告」；对话记录仍在，不会丢失。）")
    return {
        "title": "规划报告 · %s" % (topic or (question or "")[:24] or (child.get("name") or "孩子")),
        "md_body": md,
        "evidence": evidence,
        "gate": gate,
        "agent": (agent.get("display_name") or agent["name"]),
        "child_brief": child_brief(child),
        "format": "consult",
    }
