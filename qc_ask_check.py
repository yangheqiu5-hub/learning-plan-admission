# -*- coding: utf-8 -*-
"""追问改版回归：只看 /api/prepare 的判定与追问，不跑全文生成。

检查点：
1. 每条追问是否贴题
2. 冲突题是否问「按哪个算」
3. 档案零写入（md5 前后一致）
4. 检索先行：rag_source 是否为 rag、evidence 段数、判定是否拿到资料
5. 第 2 轮按 qid 复用 evidence（不重复检索、两轮资料一致）

服务需先启动（含 7871 桥接）。本地地址强制直连，避免 http_proxy 干扰。
"""
import hashlib
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:8777"
PROFILE = "data/profile.json"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def md5(path):
    return hashlib.md5(open(path, "rb").read()).hexdigest()


def prepare(q, prof, qid=None, ask_round=0, extra=None, sess=None):
    payload = {"question": q, "profile": prof}
    if qid:
        payload["qid"] = qid
    if ask_round:
        payload["ask_round"] = ask_round
    if extra:
        payload["extra_slots"] = extra
    if sess:
        payload["session_slots"] = sess
    req = urllib.request.Request(
        BASE + "/api/prepare",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    return json.load(OPENER.open(req, timeout=180))


def show_form(r):
    form = (r.get("form") or {}).get("fields") or []
    print("  追问 %d 条:" % len(form))
    for f in form:
        print("    - [%s] conflict=%s | %s | rec=%s" % (
            f.get("key"), f.get("conflict"), f.get("label"), f.get("rec")))
        print("      why:", f.get("why"))
    if not form:
        print("    （不追问）")
    return form


def main():
    before = md5(PROFILE)
    prof = json.load(open(PROFILE, encoding="utf-8"))
    questions = [
        ("内地高考报香港大学，有什么好的途径吗，学费贵吗", "L2/L5 边界+费用"),
        ("三年级孩子想学围棋，线上还是线下好", "二选一，追问须贴围棋"),
        ("孩子想学主持人和口才班，该怎么选？我们在什么区报名有影响吗", "二选一+档案区县冲突"),
        ("小学三年级到高考，中间有哪些关键节点", "L5 规划"),
        ("什么是校额到校", "L1/L4 纯概念，可给空追问"),
    ]
    for i, (q, tag) in enumerate(questions):
        print("=" * 8, tag)
        print("Q:", q)
        try:
            r = prepare(q, prof, qid="qc-ask-%d" % i)
        except Exception as exc:
            print("  失败:", exc)
            continue
        intent = r.get("intent") or {}
        print("  检索:", r.get("rag_source"), "| evidence=%d 段" % len(r.get("evidence") or []))
        print("  类型:", intent.get("id"), "|", [t.get("text", "")[:60] for t in r.get("trace", []) if t.get("code") == "T-00"])
        show_form(r)

    # 检索先行 + 第 2 轮按 qid 复用：同一 qid 两轮，evidence 必须完全一致。
    print("=" * 8, "检索先行 / qid 复用")
    q = "孩子五年级成绩中游，想走特长进好初中，跨区政策怎么走"
    qid = "qc-rag-reuse-001"
    try:
        r1 = prepare(q, prof, qid=qid)
        print("  第1轮 | rag_source=%s | evidence=%d 段" % (r1.get("rag_source"), len(r1.get("evidence") or [])))
        fields = show_form(r1)
        extra = {f["key"]: (f.get("rec") or (f.get("options") or [""])[0]) for f in fields}
        r2 = prepare(q, prof, qid=qid, ask_round=1, extra=extra,
                     sess=r1.get("session_context") or {})
        print("  第2轮 | rag_source=%s | evidence=%d 段" % (r2.get("rag_source"), len(r2.get("evidence") or [])))
        print("  两轮 evidence 一致:", r1.get("evidence") == r2.get("evidence"))
        print("  evidence 不进会话上下文:", not any(
            "evidence" in str(k).lower() for k in (r1.get("session_context") or {})))
        show_form(r2)
    except Exception as exc:
        print("  失败:", exc)

    after = md5(PROFILE)
    print("=" * 8)
    print("档案 md5 前后一致:", before == after, before[:8], after[:8])


if __name__ == "__main__":
    sys.exit(main())
