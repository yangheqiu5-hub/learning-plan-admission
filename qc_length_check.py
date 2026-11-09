# -*- coding: utf-8 -*-
"""字数回归：对若干问题跑完整 prepare → stream，打印总字数与每节字数。

用法（服务需先启动）：
    python qc_length_check.py "问题1" "问题2"

只读 data/profile.json，不写档。区间定义在 config.json 各类型的 min_chars / max_chars。
"""
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:8777"


def post(path, payload):
    req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=180)


profile = json.load(open("data/profile.json", encoding="utf-8"))
questions = sys.argv[1:] or ["内地高考报香港大学，有什么好的途径吗，学费贵吗"]

for q in questions:
    prep = json.load(post("/api/prepare", {"question": q, "profile": profile}))
    form = prep.get("form") or {}
    extra = {f["key"]: (f.get("rec") or (f.get("options") or [""])[0]) for f in form.get("fields") or []}
    body = {
        "question": q, "agent_id": prep["agent"]["id"], "slots": prep["slots"],
        "evidence": prep["evidence"], "gate": prep["gate"], "kind": prep["kind"],
        "profile": profile,
    }
    if extra:
        prep = json.load(post("/api/prepare", {"question": q, "profile": profile, "extra_slots": extra}))
        body["slots"] = prep["slots"]
    resp = post("/api/chat/stream", body)
    text = ""
    for raw in resp:
        line = raw.decode("utf-8", "ignore").strip()
        if not line.startswith("data:"):
            continue
        try:
            obj = json.loads(line[5:].strip())
        except Exception:
            continue
        if obj.get("t"):
            text += obj["t"]
    print("\n" + "=" * 70)
    print("Q:", q, "| 类型:", prep["intent"]["id"], "| 追问:", len(extra), "条")
    print("总字数:", len(text.strip()))
    for part in __import__("re").split(r"(?m)^## ", text.strip())[1:]:
        title, _, body_txt = part.partition("\n")
        print("   %-14s %d字" % (title.strip()[:14], len(body_txt)))
    print(text[:1200])
