# -*- coding: utf-8 -*-
"""100 条真实家长提问 LLM 实测：分层抽样走完整 prepare→stream 链路。
记录判定类型/章节数/字数达标率/耗时，产出实测报告。"""
import os, re, sys, json, time, random, threading, urllib.request, collections

PROJ = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, PROJ)
CORPUS = r"D:\项目\261106\doc\整理\_corpus_dump.json"
OUTDIR = os.path.join(PROJ, "test_results", "100")
os.makedirs(OUTDIR, exist_ok=True)
REPORT = r"D:\项目\261106\doc\整理\实测报告_100条_v1.md"

import server

random.seed(20261109)
corpus = json.load(open(CORPUS, encoding="utf-8"))
cfg = server.load_config()

# ---------- 分层抽样：按当前判定分层，L1-L4 保最小样本量 ----------
by_intent = collections.defaultdict(list)
for c in corpus:
    t, _ = server.detect_intent(c["text"], cfg)
    by_intent[t["id"] if t else "None"].append(c)
ALLOC = {"L1": 8, "L2": 8, "L3": 5, "L4": 9, "L5": 70}
sample = []
for tid, k in ALLOC.items():
    pool = sorted(by_intent.get(tid, []), key=lambda x: -x["n"])
    sample += random.sample(pool, min(k, len(pool)))
random.shuffle(sample)
print("抽样:", len(sample), dict(collections.Counter(
    server.detect_intent(c["text"], cfg)[0]["id"] for c in sample)))

TEST_PROFILE = {"activeId": "k1", "children": [
    {"id": "k1", "name": "测试娃", "grade": "三年级", "province": "北京市", "city": "北京市",
     "scores": {}, "intention": {}, "learned": {}}]}

def post(url, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)

def stream_text(base, body, timeout=180):
    buf = []
    with post(base + "/api/chat/stream", body, timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8").strip()
            if not line.startswith("data: "):
                continue
            obj = json.loads(line[6:])
            if obj.get("t"):
                buf.append(obj["t"])
            if obj.get("error"):
                return "".join(buf), obj["error"]
            if obj.get("done"):
                break
    return "".join(buf), None

server.webbrowser.open = lambda *a, **k: None
srv = server.ThreadingHTTPServer(("127.0.0.1", 8797), server.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:8797"

rows = []
t_all = time.time()
for i, c in enumerate(sample, 1):
    q = c["text"]
    t0 = time.time()
    intent_id, heads, expect, chars, rng, err = "?", 0, 0, 0, "", None
    try:
        pre = json.loads(post(base + "/api/prepare",
                              {"question": q, "profile": TEST_PROFILE}, 90).read().decode())
        agent = (pre.get("agent") or {}).get("id") or "general"
        intent_id = (pre.get("intent") or {}).get("id") or "L5"
        body = {"question": q, "agent_id": agent, "slots": pre.get("slots") or {},
                "evidence": pre.get("evidence") or [], "gate": pre.get("gate") or {},
                "kind": pre.get("kind") or "GENERAL", "profile": TEST_PROFILE}
        text, err = stream_text(base, body)
        chars = len(text.strip())
        intent = next((t for t in cfg["intent"]["types"] if t["id"] == intent_id), None)
        if intent:
            secs = intent.get("sections") or []
            expect = len(secs) + (1 if intent.get("action") else 0) + 2
            heads = len(re.findall(r"(?m)^## ", text))
            lo, hi = intent.get("min_chars", 300), intent.get("max_chars", 900)
            rng = "达标" if lo <= chars <= hi else "越界"
            open(os.path.join(OUTDIR, "s%03d_%s.md" % (i, intent_id)), "w",
                 encoding="utf-8").write("# %s\n%s\n\n---\n\n%s" % (q, intent_id, text))
    except Exception as exc:
        err = str(exc)
    dt = time.time() - t0
    rows.append({"i": i, "q": q, "tag": c["tag"], "intent": intent_id,
                 "heads": heads, "expect": expect, "chars": chars, "rng": rng,
                 "dt": round(dt, 1), "err": err})
    print("%03d/%d %s 字=%d 章=%d/%d %s %.0fs %s" % (
        i, len(sample), intent_id, chars, heads, expect, rng, dt, err or ""), flush=True)
srv.shutdown()

# ---------- 汇总 ----------
ok_rows = [r for r in rows if not r["err"]]
rep = ["# 实测报告：100 条真实提问走完整生成链路（v1）\n"]
rep.append("> 抽样：按判定分层（L1×8 L2×8 L3×5 L4×9 L5×70），种子 20261109。全文留档 test_results/100/。")
rep.append("> 模型分组说明：模型信息只在服务端日志（P-07），接口不返回；按日志 P-07 行统计主/备用模型请求比例见文末。\n")
rep.append("## 一、总览\n")
rep.append("| 指标 | 数值 |")
rep.append("|---|---|")
rep.append("| 请求数 | %d |" % len(rows))
rep.append("| 成功 | %d |" % len(ok_rows))
rep.append("| 失败 | %d |" % (len(rows) - len(ok_rows)))
okc = [r for r in ok_rows if r["rng"] == "达标"]
rep.append("| 字数达标 | %d/%d（%.0f%%） |" % (len(okc), len(ok_rows),
          100.0 * len(okc) / max(len(ok_rows), 1)))
hc = [r for r in ok_rows if r["heads"] == r["expect"]]
rep.append("| 章节数正确 | %d/%d（%.0f%%） |" % (len(hc), len(ok_rows),
          100.0 * len(hc) / max(len(ok_rows), 1)))
avg = sum(r["dt"] for r in ok_rows) / max(len(ok_rows), 1)
rep.append("| 平均耗时 | %.1fs |" % avg)
rep.append("\n## 二、按类型分组\n")
rep.append("| 类型 | 条数 | 字数达标率 | 章节正确率 | 平均字数 |")
rep.append("|---|---|---|---|---|")
for tid in ["L1", "L2", "L3", "L4", "L5"]:
    g = [r for r in ok_rows if r["intent"] == tid]
    if not g:
        continue
    gc = [r for r in g if r["rng"] == "达标"]
    gh = [r for r in g if r["heads"] == r["expect"]]
    rep.append("| %s | %d | %.0f%% | %.0f%% | %d |" % (
        tid, len(g), 100.0 * len(gc) / len(g), 100.0 * len(gh) / len(g),
        sum(r["chars"] for r in g) // len(g)))
rep.append("\n## 三、失败明细\n")
for r in rows:
    if r["err"]:
        rep.append("- #%d [%s] %s → %s" % (r["i"], r["intent"], r["q"][:30], r["err"]))
rep.append("\n## 四、模型来源统计（解析服务端 P-07 日志行）\n")
log_path = os.path.join(PROJ, "logs", "app-%s.log" % time.strftime("%Y%m%d"))
try:
    logtxt = open(log_path, encoding="utf-8").read()
    main_n = len(re.findall(r"模型=agnes-3.0-flash（主）", logtxt))
    bak_n = len(re.findall(r"模型=glm-4-flash（备用）", logtxt))
    rep.append("- 当日日志 P-07 行：主模型 %d 次、备用模型 %d 次（含非本次抽样的请求，仅作比例参考）" % (main_n, bak_n))
except Exception as exc:
    rep.append("- 日志解析失败：%s" % exc)
with open(REPORT, "w", encoding="utf-8") as f:
    f.write("\n".join(rep))
json.dump(rows, open(os.path.join(OUTDIR, "rows.json"), "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("报告:", REPORT, "| 总耗时 %.0fs" % (time.time() - t_all))
