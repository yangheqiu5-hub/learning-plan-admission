#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qc_partial_web_check.py —— W-14 官方硬事实缺口联网（ADR-0098）离线验收。

测什么（不依赖服务、不调模型、不触网；进程内 8790，替身模型/检索/联网）：
  1. 挑证 answerable=partial 且缺项含官方硬事实强标记 → 触发 answer-partial 联网，
     trace 记 W-14 + W-01（触发=answer-partial），coverage.web.trigger=answer-partial；
     走 official_first（即使基础配置为 False，传给 websearch 的也是 True）。
  2. 策略类 partial（缺项不含强标记：①②⑥）不触发、不联网、无 W-14。
  3. 裸词负向：缺项只有「时间」「调整」不触发（防「缺时间安排建议/调整心态方法」误伤）。
  4. 仅认模型挑证（pk.mode==model）：mode=rule 即便带 partial 官方缺项也不触发；answerable=full 不触发。
  5. 开关 on_answer_partial=False → 回退旧行为（不联网、无 W-14）；改回 True 恢复。

用法：python tests/offline/qc_partial_web_check.py
口径：任何一条 ❌ 都 exit 1。
"""
import copy
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

TMP = os.path.join(ROOT, ".qc_tmp")
CFG = os.path.join(TMP, "partial-web-cfg.json")
PORT = 8790
BASE = "http://127.0.0.1:%d" % PORT
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
FAIL, OK = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print("✅ %s" % name)
    else:
        FAIL.append(name)
        print("❌ %s %s" % (name, detail))


def write_cfg(cfg):
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def prep_cfg():
    os.makedirs(TMP, exist_ok=True)
    cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    app = cfg.setdefault("app", {})
    app["host"] = "127.0.0.1"
    app["share_pin"] = ""
    llm = cfg.setdefault("llm", {})
    llm["enabled"] = True
    llm["api_key"] = "test-key"
    llm["base_url"] = "http://127.0.0.1:7899/v1"
    llm["model"] = "test-model"
    (llm.get("fallback") or {})["enabled"] = False
    cfg.setdefault("routing", {})["mode"] = "rule"
    ic = cfg.setdefault("intent", {})
    ic.setdefault("consult", {})["default_mode"] = "off"
    ic.setdefault("split", {})["enabled"] = False
    cfg.setdefault("rag", {})["enabled"] = True
    ws = cfg.setdefault("web_search", {})
    ws["enabled"] = True
    ws["api_key"] = "test-key"
    ws["serper_api_key"] = "test-key"
    ws["on_answer_partial"] = True
    ws["official_first"] = False   # 基础为 False，触发 answer-partial 时必须被强制成 True
    write_cfg(cfg)
    return cfg


CFG_DATA = prep_cfg()
os.environ["QC_SKIP_OPEN"] = "1"
appconfig = __import__("core.config", fromlist=["config"])
appconfig.CONFIG_PATH = CFG
appconfig._LAST_GOOD["cfg"] = None
import server  # noqa: E402

TYPES = {t["id"]: t for t in (CFG_DATA.get("intent") or {}).get("types") or []}
STATE = {"pick": {}, "web_calls": [], "last_rag_query": ""}


def _detect(question, cfg, child=None, agent=None, evidence=None, got_out=None, want_ask=True):
    return copy.deepcopy(TYPES.get("L5")), "模型判定 L5（替身）"


server.detect_intent = _detect

EV = [{"chunk_id": "A1", "title": "选科时间表",
       "content": "选科时间节点一般由学校教务通知，高一下学期期中前后完成预选。"}]


def _fake_rag(q, cfg, rid=None, **kw):
    STATE["last_rag_query"] = str(q or "")
    ev = copy.deepcopy(EV)
    for i, e in enumerate(ev, 1):
        e["id"] = i
    cov = {"status": "full"}
    if STATE.get("pick"):
        cov["pick"] = dict(STATE["pick"])
    return ev, "rag", cov, ev


server.rag_search = _fake_rag


def _fake_llm_complete(cfg, messages, max_tokens=1200, temperature=0.3, timeout=None):
    return ""


def _fake_stream(cfg, messages):
    return iter(["标准兜底回答"])


server.llm_complete = _fake_llm_complete
server.llm_stream_iter = _fake_stream


def _fake_web_search(q, cfg, rid="-", provinces=None):
    STATE["web_calls"].append({"q": q, "official_first":
                                bool((cfg.get("web_search") or {}).get("official_first"))})
    return [{
        "title": "北京市教育委员会关于选科工作的通知",
        "url": "https://jw.beijing.gov.cn/a.html",
        "content": "选科时间与调整规定以学校通知为准。",
        "domain": "jw.beijing.gov.cn",
        "tier": "official", "official": True,
    }]


server.websearch.search = _fake_web_search

PROFILE = {"activeId": "k1", "children": [{
    "id": "k1", "name": "小明", "grade": "高一", "province": "北京", "city": "北京",
    "district": "海淀区", "role": "", "gender": "", "intention": {}, "potential": "",
    "demo": False,
}]}


def prepare(question, extra=None):
    body = {"question": question, "qid": "pw-%d" % int(time.time() * 1000),
            "profile": PROFILE, "session_context": {}, "entry": "admission"}
    body.update(extra or {})
    req = urllib.request.Request(BASE + "/api/prepare",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with OP.open(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def codes_of(d):
    return [t.get("code") for t in (d.get("trace") or [])]


def web_trigger_of(d):
    return ((d.get("coverage") or {}).get("web") or {}).get("trigger")


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        print("\n── 1. ③④ 官方硬事实 partial → 触发 answer-partial（W-14）──")
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                        "ans_missing": "官方选科报名时间节点"}
        STATE["web_calls"].clear()
        d = prepare("高一年级什么时候定选科最合适")
        cd = codes_of(d)
        check("③ 缺项=官方选科报名时间节点 → trace 记 W-14", "W-14" in cd, str(cd))
        check("③ coverage.web.trigger=answer-partial",
              web_trigger_of(d) == "answer-partial", web_trigger_of(d))
        check("③ W-01 联网补充 trace 记触发=answer-partial",
              any(t.get("code") == "W-01" and "触发=answer-partial" in (t.get("text") or "")
                  for t in (d.get("trace") or [])),
              json.dumps(d.get("trace"), ensure_ascii=False)[:300])
        check("③ 联网证据并入 evidence（web:jw.beijing.gov.cn）",
              any(str(e.get("source") or "").startswith("web:") for e in (d.get("evidence") or [])),
              [e.get("source") for e in (d.get("evidence") or [])])
        check("③ answer-partial 强制 official_first=True 传给 websearch",
              bool(STATE["web_calls"]) and STATE["web_calls"][-1]["official_first"] is True,
              STATE["web_calls"])
        wq = STATE["web_calls"][-1]["q"] if STATE["web_calls"] else ""
        # 题面已含「选科」→ 入口补词不触发；联网查询应与检索同用 search_query
        check("③ 联网查询=search_query（与检索同一问句）",
              wq == STATE.get("last_rag_query") and "什么时候定选科" in wq,
              "web=%r rag=%r" % (wq, STATE.get("last_rag_query")))

        STATE["pick"] = {"mode": "model", "answerable": "partial",
                        "ans_missing": "中途调整选科的具体规定"}
        STATE["web_calls"].clear()
        d = prepare("高二中途还能调整选科吗")
        cd = codes_of(d)
        check("④ 缺项=中途调整选科的具体规定 → trace 记 W-14", "W-14" in cd, str(cd))
        check("④ coverage.web.trigger=answer-partial",
              web_trigger_of(d) == "answer-partial", web_trigger_of(d))
        check("④ 调了联网且 official_first=True",
              bool(STATE["web_calls"]) and STATE["web_calls"][-1]["official_first"] is True,
              STATE["web_calls"])

        print("\n── 2. 策略类 partial（①②⑥）不触发、不联网 ──")
        negatives = [
            ("① 中等生必须选物理吗？", "中等生选科策略与成绩适配建议"),
            ("基础差的学生，选什么组合更容易上本科", "针对基础差学生的具体组合推荐"),
            ("高三志愿填报，“冲稳保”的梯度怎么把握？", "冲稳保梯度划分与填报策略"),
            ("高一选科后成绩下滑怎么办", "学习方法与心态调整建议"),
            ("高三一模后时间怎么安排", "时间安排建议"),
        ]
        for q, miss in negatives:
            STATE["pick"] = {"mode": "model", "answerable": "partial", "ans_missing": miss}
            STATE["web_calls"].clear()
            d = prepare(q)
            cd = codes_of(d)
            check("不触发（缺项=%s）→ 无 W-14/W-01、未调联网" % miss,
                  "W-14" not in cd and "W-01" not in cd and not STATE["web_calls"]
                  and web_trigger_of(d) is None,
                  "codes=%s web=%s calls=%d" % (cd, web_trigger_of(d), len(STATE["web_calls"])))

        # 可选加固（评审建议）：只认模型挑证；规则序/fallback 即便带 partial 也不触发
        STATE["pick"] = {"mode": "rule", "answerable": "partial",
                        "ans_missing": "官方选科报名时间节点"}
        STATE["web_calls"].clear()
        d = prepare("高一年级什么时候定选科最合适")
        cd = codes_of(d)
        check("mode=rule（非模型挑证）→ 不触发 W-14/W-01、不联网",
              "W-14" not in cd and "W-01" not in cd and not STATE["web_calls"]
              and web_trigger_of(d) is None,
              "codes=%s web=%s calls=%d" % (cd, web_trigger_of(d), len(STATE["web_calls"])))

        STATE["pick"] = {"mode": "model", "answerable": "full", "ans_missing": ""}
        STATE["web_calls"].clear()
        d = prepare("高一年级什么时候定选科最合适")
        cd = codes_of(d)
        check("answerable=full → 不触发",
              "W-14" not in cd and "W-01" not in cd and not STATE["web_calls"],
              "codes=%s" % cd)

        print("\n── 3. 开关关闭 → 回退旧行为；打开 → 恢复 ──")
        off = copy.deepcopy(CFG_DATA)
        off["web_search"]["on_answer_partial"] = False
        write_cfg(off)
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                        "ans_missing": "官方选科报名时间节点"}
        STATE["web_calls"].clear()
        d = prepare("高一年级什么时候定选科最合适")
        cd = codes_of(d)
        check("开关关：partial+官方缺项 → 无 W-14、无 W-01、不联网",
              "W-14" not in cd and "W-01" not in cd and not STATE["web_calls"]
              and web_trigger_of(d) is None,
              "codes=%s web=%s calls=%d" % (cd, web_trigger_of(d), len(STATE["web_calls"])))
        write_cfg(CFG_DATA)
        STATE["web_calls"].clear()
        d = prepare("高一年级什么时候定选科最合适")
        check("开关开回：W-14 恢复触发",
              "W-14" in codes_of(d) and bool(STATE["web_calls"]),
              "codes=%s calls=%d" % (codes_of(d), len(STATE["web_calls"])))
    finally:
        try:
            write_cfg(CFG_DATA)
        except OSError:
            pass
        srv.shutdown()
        srv.server_close()

    print("")
    if FAIL:
        print("❌ %d 项未过：%s" % (len(FAIL), "；".join(FAIL)))
        return 1
    print("✅ W-14 官方硬事实缺口联网 %d 项全部通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
