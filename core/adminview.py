# -*- coding: utf-8 -*-
"""管理台数据（lan-share 03）：解析单题日志 + 账号视角，给 /admin 页面渲染。

只读现有数据（logs/YYYYMMDD/*.log + data/accounts*），不新增任何存储。
解析宽容：认不出的行不炸页面，字段缺就缺——管理台是给人看日志的，
不是给日志考试用的。每题文件的头两行是准的（时间戳文件名 + 「# 问题：」头），
其余字段全靠正则从行里抠，抠不到留空。
"""
import csv
import io
import json
import os
import re
import time

from core import accounts

LOGS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")

_RE_QID = re.compile(r"\[([^\]]{3,80})\] ─────── 新问题")
_RE_ACCOUNT = re.compile(r"账号：(.+?)（(\d+)）")
# 不能写成 [^|]+：日志每行都以 "HH:MM:SS | " 开头，字符类会在换行处继续吃，
# 把下一行的时间戳一起吞进专家名（实测「学科\n09:00:05」）。排除换行即可。
_RE_AGENT = re.compile(r"R-01 路由 → ([^|\r\n]+)")
_RE_CHARS = re.compile(r"输出=(\d+)字")
_RE_ELAPSED = re.compile(r"耗时=([\d.]+)s")
_RE_EVID = re.compile(r"命中=(\d+) 段")
_RE_CLOSED = re.compile(r"收口=(是|否)")
# re.M 不能少：全文行后面还有 postcheck 等日志，不加多行模式时 $ 只认整个文件末尾
_RE_FULLTEXT = re.compile(r"回答全文｜(.*)$", re.M)


def _is_question_log(fname):
    return not (fname.startswith("_") or fname.startswith("rag-")) and fname.endswith(".log")


def extract_answer(raw):
    """从日志原文里抠「回答全文」那一行（JSON 字符串）；没有返回 None。

    倒序找：一轮问诊/生成可能记多次，取最后一次（家长最终看到的那份）。
    """
    for ln in reversed(str(raw or "").splitlines()):
        m = _RE_FULLTEXT.search(ln)
        if m:
            try:
                return json.loads(m.group(1))
            except ValueError:
                return m.group(1)
    return None


def _files_of(day):
    d = os.path.join(LOGS_DIR, str(day))
    if not os.path.isdir(d):
        return []
    return sorted((f for f in os.listdir(d) if _is_question_log(f)), reverse=True)


def parse_one(day, fname, with_text=True):
    """一个日志文件 → 一条摘要（字段宽容，缺了就是 None）。

    with_text=False 时跳过「回答全文」解析——跨天搜索只取指标，
    省掉每行一次整文件 JSON 反序列化；全文仍由 read_log 按需取。
    """
    path = os.path.join(LOGS_DIR, str(day), fname)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    raw = "\n".join(lines)
    qid_m = _RE_QID.search(raw)
    # rag 自检这类没有「新问题」行的文件不是家长提问，不进列表
    if not qid_m:
        return None
    question = ""
    for ln in lines[:4]:
        if ln.startswith("# 问题："):
            question = ln[len("# 问题："):].strip()
            break
    acc = _RE_ACCOUNT.search(raw)
    text = extract_answer(raw) if with_text else None
    chars = _RE_CHARS.findall(raw)
    elapsed = _RE_ELAPSED.findall(raw)
    evid = _RE_EVID.findall(raw)
    closed = _RE_CLOSED.findall(raw)
    agent = _RE_AGENT.search(raw)
    t = fname.split("-", 1)[0]
    return {
        "day": str(day),
        "file": fname,
        "time": ("%s:%s:%s" % (t[0:2], t[2:4], t[4:6])) if len(t) >= 6 else t,
        "qid": qid_m.group(1),
        "question": question,
        "account": ("%s（%s）" % (acc.group(1), acc.group(2))) if acc else "",
        "account_phone": acc.group(2) if acc else "",
        "agent": agent.group(1).strip() if agent else "",
        "chars": int(chars[-1]) if chars else None,
        "elapsed": float(elapsed[-1]) if elapsed else None,
        "evidence": int(evid[-1]) if evid else None,
        "closed": closed[-1] if closed else "",
        "warnings": sum(1 for ln in lines if "| WARNING" in ln),
        "text": text,
    }


def day_summary(day):
    """一天的提问列表，时间倒序。只含家长提问（有「新问题」行）的文件。

    不带回答全文：一天几十条全文会把列表 JSON 撑大好几倍，正文由
    read_log 在详情视图里单独取。
    """
    items = []
    for f in _files_of(day):
        one = parse_one(day, f)
        if one:
            one.pop("text", None)
            items.append(one)
    return items


def _safe_log_path(day, fname):
    """logs/<day>/<fname> 的绝对路径；越界/非法返回 None。

    文件名来自 qclog 的 slug，只过滤了 Windows 非法字符，中文标点（。！；「」…）
    都会保留，所以不能按字符白名单卡——改成结构校验：日期八位、无路径分隔符、
    不是隐藏/桥接日志、解析后仍落在该天目录内。
    """
    day = str(day or "")
    fname = str(fname or "")
    if not re.fullmatch(r"\d{8}", day):
        return None
    if not fname or fname != os.path.basename(fname) or "\\" in fname:
        return None
    if not _is_question_log(fname):
        return None
    base = os.path.realpath(os.path.join(LOGS_DIR, day))
    path = os.path.realpath(os.path.join(base, fname))
    if os.path.dirname(path) != base:
        return None
    return path


def read_log(day, fname):
    """单题日志原文（详情视图用）。路径校验见 _safe_log_path。"""
    path = _safe_log_path(day, fname)
    if not path or not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def accounts_view():
    """账号视角（v1）：账号表 + 每账号档案摘要。提问历史由问题流的 account 字段在前端过滤。"""
    rows = []
    for phone, rec in sorted(accounts.list_accounts().items(),
                             key=lambda kv: str(kv[1].get("last_seen") or ""), reverse=True):
        prof = accounts.read_profile(phone)
        kids = []
        for k in (prof or {}).get("children") or []:
            kids.append({
                "name": k.get("name") or "",
                "grade": k.get("grade") or "",
                "district": (k.get("district") or k.get("city") or ""),
            })
        rows.append({
            "phone": phone,
            "name": rec.get("name") or "",
            "created": rec.get("created") or "",
            "last_seen": rec.get("last_seen") or "",
            "kids": kids,
        })
    return rows


def today():
    return time.strftime("%Y%m%d")


def _norm_day(value, fallback):
    """'YYYYMMDD' 合法则原样返回，否则回落 fallback。"""
    v = str(value or "").strip()
    return v if re.fullmatch(r"\d{8}", v) else fallback


def _day_dirs():
    """logs/ 下所有真实存在的日期目录，新的在前。"""
    if not os.path.isdir(LOGS_DIR):
        return []
    return sorted((d for d in os.listdir(LOGS_DIR)
                   if re.fullmatch(r"\d{8}", d)
                   and os.path.isdir(os.path.join(LOGS_DIR, d))), reverse=True)


MAX_RANGE_DAYS = 92
MAX_ROWS = 1000


def search_questions(day_from=None, day_to=None, account="", q="", limit=500):
    """管理台 · 跨天问题流（A 块）：日期区间 + 账号 + 关键词检索。

    只读日志：按天倒序、天内按文件名（HHMMSS 前缀）倒序；命中到 limit 即停，
    truncated 标记「还有更多没取」。日期与 limit 都钳制，坏参数不炸页面。
    """
    to_day = _norm_day(day_to, today())
    from_day = _norm_day(day_from, to_day)
    if from_day > to_day:
        from_day, to_day = to_day, from_day
    try:
        limit = max(1, min(MAX_ROWS, int(limit)))
    except (TypeError, ValueError):
        limit = 500
    in_range = [d for d in _day_dirs() if from_day <= d <= to_day]
    truncated = len(in_range) > MAX_RANGE_DAYS
    days = in_range[:MAX_RANGE_DAYS]
    acc = str(account or "").strip()
    kw = str(q or "").strip().lower()
    items, scanned = [], 0
    for day in days:
        for fname in _files_of(day):
            scanned += 1
            one = parse_one(day, fname, with_text=False)
            if not one:
                continue
            if acc:
                label = one.get("account") or ""
                if acc not in label and acc != (one.get("account_phone") or ""):
                    continue
            if kw and kw not in ((one.get("question") or "") + " " + (one.get("qid") or "")).lower():
                continue
            items.append(one)
            if len(items) >= limit:
                truncated = True
                break
        if len(items) >= limit:
            break
    return {"items": items, "scanned": scanned, "truncated": truncated,
            "from": from_day, "to": to_day, "limit": limit}


_CSV_COLUMNS = ("日期", "时间", "账号", "手机号", "qid", "问题", "专家",
                "字数", "耗时(秒)", "证据(段)", "收口", "警告数", "日志文件")


def _csv_cell(value):
    """CSV 单元格：None→空串；'=+-@' 开头前置单引号，防 Excel 公式注入。"""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def search_csv(items):
    """把 search_questions 的结果转成 CSV 文本（BOM 由 server 的 _csv 加）。"""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(_CSV_COLUMNS)
    for one in items or []:
        writer.writerow([
            _csv_cell(one.get("day")), _csv_cell(one.get("time")),
            _csv_cell(one.get("account")), _csv_cell(one.get("account_phone")),
            _csv_cell(one.get("qid")), _csv_cell(one.get("question")),
            _csv_cell(one.get("agent")), _csv_cell(one.get("chars")),
            _csv_cell(one.get("elapsed")), _csv_cell(one.get("evidence")),
            _csv_cell(one.get("closed")), _csv_cell(one.get("warnings")),
            _csv_cell(one.get("file")),
        ])
    return buf.getvalue()

# ---------------- 管理台 B 块：指标看板 ----------------

# trace code 只在 WARNING 行里抠：[E-05] / 「W-01 触发」这类都归一成「E-05」「W-01」。
_RE_CODE = re.compile(r"\b([A-Z])-(\d{2})\b")


def _codes_of(path):
    """一天里每题日志的 WARNING 行 → trace code 列表（去重计数在 metrics 里做）。"""
    codes = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "| WARNING" not in line:
                    continue
                # 没有 trace code 的 WARNING（如 [rag] 挑证挑空、[auth] 登录失败）也要计数，
                # 否则「警告总数」和「错误码 Top」对不上，看板上会出现解释不了的差额。
                found = ["%s-%s" % m for m in _RE_CODE.findall(line)]
                codes.extend(found or ["（未编码）"])
    except OSError:
        pass
    return codes


def _median(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else round((vals[mid - 1] + vals[mid]) / 2.0, 2)


def metrics(day_from=None, day_to=None, account=""):
    """管理台 · 指标看板（B 块）：把区间内的题日志聚成四组数。

    只读日志，口径与 A 块导出一致（同一句 search_questions）：题数/耗时/证据/警告
    的数字必须能和 CSV 对上，测试脚本 qc_admin_metrics.py 就是拿这条做断言的。
    """
    res = search_questions(day_from, day_to, account=account, limit=MAX_ROWS)
    items = res["items"]
    elaps = [it["elapsed"] for it in items if it.get("elapsed") is not None]
    evids = [it["evidence"] for it in items if it.get("evidence") is not None]
    by_agent = {}
    for it in items:
        key = it.get("agent") or "（未记录）"
        slot = by_agent.setdefault(key, {"n": 0, "elapsed": []})
        slot["n"] += 1
        if it.get("elapsed") is not None:
            slot["elapsed"].append(it["elapsed"])
    agents = sorted(
        ({"agent": k, "n": v["n"],
          "avg_elapsed": round(sum(v["elapsed"]) / len(v["elapsed"]), 2) if v["elapsed"] else None}
         for k, v in by_agent.items()),
        key=lambda x: (-x["n"], x["agent"]))
    code_count = {}
    for day in sorted({it["day"] for it in items}):
        for fname in _files_of(day):
            path = os.path.join(LOGS_DIR, day, fname)
            for code in _codes_of(path):
                code_count[code] = code_count.get(code, 0) + 1
    top = sorted(code_count.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
    hist = {"0": 0, "1-3": 0, "4-7": 0, "8+": 0}
    for n in evids:
        if n <= 0:
            hist["0"] += 1
        elif n <= 3:
            hist["1-3"] += 1
        elif n <= 7:
            hist["4-7"] += 1
        else:
            hist["8+"] += 1
    slow = sorted((it for it in items if it.get("elapsed") is not None),
                  key=lambda it: -it["elapsed"])[:10]
    zero = [it for it in items if it.get("evidence") == 0]
    accounts = sorted({it["account_phone"] for it in items if it.get("account_phone")})
    return {
        "from": res["from"], "to": res["to"], "truncated": res["truncated"],
        "totals": {
            "questions": len(items),
            "accounts": len(accounts),
            "avg_elapsed": round(sum(elaps) / len(elaps), 2) if elaps else None,
            "median_elapsed": _median(elaps),
            "avg_evidence": round(sum(evids) / float(len(evids)), 2) if evids else None,
            "warnings": sum(it.get("warnings") or 0 for it in items),
            "zero_evidence": len(zero),
            "no_answer": sum(1 for it in items if not it.get("closed")),
        },
        "by_agent": agents,
        "warnings_top": [{"code": c, "n": n} for c, n in top],
        "slowest": [{"day": it["day"], "time": it["time"], "file": it["file"],
                     "account": it["account"], "question": it["question"],
                     "elapsed": it["elapsed"], "evidence": it["evidence"]} for it in slow],
        "evidence_hist": hist,
    }


# ---------------- 管理台 C 块：反馈清单导出 ----------------

_RE_EVID_LINE = re.compile(r"命中=(\d+) 段")


def feedback_markdown(day_from=None, day_to=None, account="", limit=200):
    """管理台 · 反馈清单（C 块）：每题一节 Markdown，回答全文用引用块。

    与 CSV 的分工：CSV 一行一题便于算数；这份给人读、可直接贴给提反馈的同事。
    回答全文按需解析（with_text=True），所以条数钳到 limit（默认 200）。
    """
    res = search_questions(day_from, day_to, account=account, limit=limit)
    out = ["# 成长罗盘 · 反馈清单 %s — %s" % (res["from"], res["to"]), ""]
    out.append("共 %d 题%s。" % (len(res["items"]), "（已截断，请缩小日期区间）" if res["truncated"] else ""))
    for it in res["items"]:
        one = parse_one(it["day"], it["file"], with_text=True) or it
        out.append("")
        out.append("## %s %s · %s" % (one.get("day", ""), one.get("time", ""), one.get("account") or "未登录"))
        out.append("")
        out.append("**问题**：%s" % (one.get("question") or "（未记录）"))
        out.append("")
        out.append("- 专家：%s｜耗时：%s｜字数：%s｜证据：%s 段｜收口：%s｜警告：%s" % (
            one.get("agent") or "—",
            "%ss" % one["elapsed"] if one.get("elapsed") is not None else "—",
            one.get("chars") if one.get("chars") is not None else "—",
            one.get("evidence") if one.get("evidence") is not None else "—",
            one.get("closed") or "—",
            one.get("warnings") or 0))
        out.append("- qid：%s｜日志：%s/%s" % (one.get("qid") or "—", one.get("day", ""), one.get("file", "")))
        out.append("- trace code：%s" % ("、".join(_codes_of(os.path.join(LOGS_DIR, one["day"], one["file"]))[:8]) or "无"))
        out.append("")
        text = (one.get("text") or "").strip()
        if not text:
            out.append("> （本题日志未记回答全文——旧日志或生成中断）")
        else:
            for line in text.splitlines():
                out.append("> " + line if line.strip() else ">")
    return "\n".join(out) + "\n"
