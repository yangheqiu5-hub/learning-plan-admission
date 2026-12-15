# -*- coding: utf-8 -*-
"""五类问题 A/B 测试：新骨架（当前 config）vs 旧骨架（7431f19）。
各起一个临时端口服务实例，同一组问题跑 prepare + chat/stream，
保存全文并输出对比指标。纯测试脚本，跑完即删。"""
import json, os, re, sys, threading, time, urllib.request
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _ROOT)
import server

QUESTIONS = [
    ("q1_概念", "奥尔夫音乐启蒙是啥，我们以前都不知道就没做，然后现在也4岁半了，还需要吗"),
    ("q2_原因", "不分流是不是更应该买学区房，珠心算为什么不好"),
    ("q3_方案", "內地高考报香港大学，有什么好的途徑吗，学费贵吗"),
    ("q4_检核", "老师 请问《美丽的数学系列》《熊津数学图画书》这两套书 哪个更适合我家孩子 今年要上小学一年级了"),
    ("q5_对比", "孩子马上要上一年级了，你帮忙参考一下，是去大家公认教的好的老教师班级，还是选一个认识的老师班级？"),
]
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "test_results")
os.makedirs(OUT, exist_ok=True)
REAL_CFG = os.path.abspath(server.CONFIG_PATH)  # 原始真实配置路径，suite 内打点不影响对方
TEST_PROFILE = {"activeId": "k1", "children": [
    {"id": "k1", "name": "测试娃", "grade": "一年级", "province": "北京市", "city": "北京市",
     "scores": {}, "intention": {}, "learned": {}}]}


def post_json(url, body, timeout=120):
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))


def read_sse(url, body, timeout=240):
    """读 SSE 流，拼接 t 字段，done/error 结束。"""
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    buf, err = [], None
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8").strip()
            if not line.startswith("data: "):
                continue
            obj = json.loads(line[6:])
            if obj.get("t"):
                buf.append(obj["t"])
            if obj.get("error"):
                err = obj["error"]
            if obj.get("done"):
                break
    return "".join(buf), err


def analyze(intent, text):
    """客户端复刻 G-12 逻辑 + 额外指标。"""
    secs = intent.get("sections") or []
    expect = len(secs) + (1 if intent.get("action") else 0) + 2  # +提醒 +下一步
    heads = len(re.findall(r"(?m)^## ", text))
    n = len(text.strip())
    lo, hi = intent.get("min_chars", 300), intent.get("max_chars", 900)
    return {
        "heads": heads, "expect": expect, "chars": n,
        "chars_ok": lo <= n <= hi, "next_ask": "下一步可以问" in text,
        "marks": len(re.findall(r"[✅❌]", text)),
        "bad_emoji": len(re.findall(r"[📌📊💬1️⃣2️⃣3️⃣]", text)),
    }


def run_suite(tag, port, intent_override=None):
    cfg = json.load(open(REAL_CFG, encoding="utf-8"))
    cfg["app"]["port"] = port
    if intent_override is not None:
        cfg["intent"]["types"] = intent_override
    tmp = os.path.join(OUT, "_cfg_%d.json" % port)
    json.dump(cfg, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    server.CONFIG_PATH = os.path.abspath(tmp)
    srv = server.ThreadingHTTPServer(("127.0.0.1", port), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port
    rows = []
    try:
        for label, q in QUESTIONS:
            t0 = time.time()
            try:
                pre = post_json(base + "/api/prepare", {"question": q, "profile": TEST_PROFILE})
                agent = (pre.get("agent") or {}).get("id") or "general"
                intent_id = (pre.get("intent") or {}).get("id")
                body = {"question": q, "agent_id": agent, "slots": pre.get("slots") or {},
                        "evidence": pre.get("evidence") or [], "gate": pre.get("gate") or {},
                        "kind": pre.get("kind") or "GENERAL", "profile": TEST_PROFILE}
                text, err = read_sse(base + "/api/chat/stream", body)
            except Exception as exc:
                text, err, intent_id, agent = "请求失败：%s" % exc, str(exc), "?", "?"
            dt = time.time() - t0
            intent = next((t for t in cfg["intent"]["types"] if t["id"] == intent_id), None)
            m = analyze(intent, text) if intent and not err else {}
            fn = os.path.join(OUT, "%s_%s.md" % (tag, label))
            open(fn, "w", encoding="utf-8").write(
                "# %s %s\n判定类型=%s 专家=%s 字数=%s 耗时=%.0fs error=%s\n\n---\n\n%s"
                % (tag, label, intent_id, agent, m.get("chars", "?"), dt, err, text))
            rows.append({"label": label, "intent": intent_id, "agent": agent, "dt": dt,
                         "err": err, "file": fn, **m})
            print("%-8s %-6s 判定=%-3s 专家=%-9s 章节=%s/%s 字=%s(%s) ✅❌=%s 坏emoji=%s 反问=%s %.0fs %s" % (
                tag, label, intent_id, agent, m.get("heads", "?"), m.get("expect", "?"),
                m.get("chars", "?"), "达标" if m.get("chars_ok") else "越界", m.get("marks", "?"),
                m.get("bad_emoji", "?"), "有" if m.get("next_ask") else "无", dt, err or ""), flush=True)
    finally:
        srv.shutdown()
        os.remove(tmp)
    return rows


old = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tests", "fixtures", "_old_intent.json"), encoding="utf-8"))
print("===== 新骨架（feat/intent-strategy）=====", flush=True)
new_rows = run_suite("new", 8798)
print("===== 旧骨架（main 7431f19）=====", flush=True)
old_rows = run_suite("old", 8799, intent_override=old["types"])
json.dump({"new": new_rows, "old": old_rows}, open(os.path.join(OUT, "summary.json"), "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("DONE", flush=True)
