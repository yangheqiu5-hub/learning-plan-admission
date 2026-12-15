# -*- coding: utf-8 -*-
"""咨询口径字数检查：prepare → chat/stream，打印证据数/覆盖/首字/输出字数/收口。

用法（服务需先启动）：python qc_consult_len.py "问题1" "问题2"
不写档案、不改配置；只读 data/profile.json。
"""
import json
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # GBK 控制台坑（纪律 6）
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 系统代理会劫持 127.0.0.1

BASE = "http://127.0.0.1:8779"  # worktree 端口（主仓版为 8777）


def post(path, payload, timeout=300):
    req = urllib.request.Request(BASE + path,
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


profile = json.load(open("data/profile.json", encoding="utf-8"))
questions = sys.argv[1:]
for idx, q in enumerate(questions):
    qid = "lenchk-%d-%d" % (int(time.time()), idx)
    t0 = time.time()
    prep = json.load(post("/api/prepare", {"question": q, "profile": profile, "qid": qid}))
    t_prep = time.time() - t0
    agent = prep.get("agent") or {}
    ev = prep.get("evidence") or []
    cov = prep.get("coverage") or {}
    body = {"question": q, "qid": qid, "agent_id": agent.get("id"),
            "slots": prep.get("slots") or {}, "evidence": ev, "coverage": cov,
            "gate": prep.get("gate") or {}, "kind": prep.get("kind") or "GENERAL",
            "profile": profile, "messages": [], "ask_round": 0}
    t_stream = time.time()
    resp = post("/api/chat/stream", body)
    text, first, closed = "", None, None
    for raw in resp:
        line = raw.decode("utf-8", "ignore").strip()
        if not line.startswith("data:"):
            continue
        try:
            obj = json.loads(line[5:].strip())
        except Exception:
            continue
        if obj.get("t"):
            if first is None:
                first = time.time() - t_stream
            text += obj["t"]
        if obj.get("done"):
            closed = obj.get("consult_closed")
    n = len(text.strip())
    print("")
    print("=" * 66)
    print("Q: %s" % q)
    print("官=%s | 证据=%d段 | 覆盖=%s | prepare=%.0fs | 首字=%s | 输出=%d字 | 收口=%s" % (
          agent.get("id"), len(ev), cov.get("status"), t_prep,
          ("%.1fs" % first) if first else "-", n, closed))
    print("---- 正文前 700 字 ----")
    print(text.strip()[:700])
