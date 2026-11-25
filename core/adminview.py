# -*- coding: utf-8 -*-
"""管理台数据（lan-share 03）：解析单题日志 + 账号视角，给 /admin 页面渲染。

只读现有数据（logs/YYYYMMDD/*.log + data/accounts*），不新增任何存储。
解析宽容：认不出的行不炸页面，字段缺就缺——管理台是给人看日志的，
不是给日志考试用的。每题文件的头两行是准的（时间戳文件名 + 「# 问题：」头），
其余字段全靠正则从行里抠，抠不到留空。
"""
import json
import os
import re
import time

from core import accounts

LOGS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")

_RE_QID = re.compile(r"\[([^\]]{3,80})\] ─────── 新问题")
_RE_ACCOUNT = re.compile(r"账号：(.+?)（(\d+)）")
_RE_AGENT = re.compile(r"R-01 路由 → ([^|]+)")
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


def parse_one(day, fname):
    """一个日志文件 → 一条摘要（字段宽容，缺了就是 None）。"""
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
    text = extract_answer(raw)
    chars = _RE_CHARS.findall(raw)
    elapsed = _RE_ELAPSED.findall(raw)
    evid = _RE_EVID.findall(raw)
    closed = _RE_CLOSED.findall(raw)
    agent = _RE_AGENT.search(raw)
    t = fname.split("-", 1)[0]
    return {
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
