# -*- coding: utf-8 -*-
"""追问改版回归：只看 /api/prepare 的判定与追问，不跑全文生成。

检查点：
1. 每条追问是否贴题（有 anchor、不像模板）
2. 冲突题是否问「按哪个算」
3. 档案零写入（md5 前后一致）
"""
import hashlib
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:8777"
PROFILE = "data/profile.json"


def md5(path):
    return hashlib.md5(open(path, "rb").read()).hexdigest()


def prepare(q, prof):
    req = urllib.request.Request(
        BASE + "/api/prepare",
        data=json.dumps({"question": q, "profile": prof}).encode(),
        headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=180))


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
    for q, tag in questions:
        print("=" * 8, tag)
        print("Q:", q)
        try:
            r = prepare(q, prof)
        except Exception as exc:
            print("  失败:", exc)
            continue
        intent = r.get("intent") or {}
        print("  类型:", intent.get("id"), "|", [t.get("text", "")[:60] for t in r.get("trace", []) if t.get("code") == "T-00"])
        form = (r.get("form") or {}).get("fields") or []
        print("  追问 %d 条:" % len(form))
        for f in form:
            print("    - [%s]%s conflict=%s | %s | rec=%s" % (
                f.get("key"), "", f.get("conflict"), f.get("label"), f.get("rec")))
            print("      why:", f.get("why"))
        if not form:
            print("    （不追问）")
    after = md5(PROFILE)
    print("=" * 8)
    print("档案 md5 前后一致:" , before == after, before[:8], after[:8])


if __name__ == "__main__":
    sys.exit(main())
