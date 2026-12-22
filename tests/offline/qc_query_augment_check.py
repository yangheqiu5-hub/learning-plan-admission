#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qc_query_augment_check.py —— ADR-0099 阶段一：入口检索补词收窄 + rag_query 隔离 离线验收。

测什么（不依赖服务、不调模型、不触网；进程内 8788，检索/模型/联网替身）：
  1. 六题与锚点题：真实语料短名单 gate=ok → 不补词、不记 W-11；金标仍在原始 top20/前五。
  2. 入口配置：admission 打开、policy/learning 关闭；六题里带触发词的题不补。
  3. 升学政策入口：会话区海淀拼进检索问句，W-11 不附加「（高中选科）」、不改写 search_query。
  4. 只有弱短名单（weak-top/too-few-hits/core-only）才 W-11；ok/small-scope、fs.enabled=false、
     query_augment.enabled=false 不补；require_weak=false 放开。
  5. 补词只进 rag_query：validity_gate / _province_gap / _entity_gap / W-01 web_query 仍吃原问句。

用法：python tests/offline/qc_query_augment_check.py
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
CFG = os.path.join(TMP, "query-augment-cfg.json")
PORT = 8788
BASE = "http://127.0.0.1:%d" % PORT
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
FAIL, OK = [], []
SUFFIX = "（高中选科）"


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
    time.sleep(0.02)


def prep_cfg():
    os.makedirs(TMP, exist_ok=True)
    cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    app = cfg.setdefault("app", {})
    app["host"] = "127.0.0.1"
    app["share_pin"] = ""
    app["deep_mode"] = True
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
    ws["enabled"] = False
    for k in ("on_answer_no", "on_answer_partial", "on_province_gap", "on_entity_gap", "on_pick_rule"):
        ws[k] = False
    ws["policy_only"] = True
    write_cfg(cfg)
    return cfg


CFG_DATA = prep_cfg()
os.environ["QC_SKIP_OPEN"] = "1"
appconfig = __import__("core.config", fromlist=["config"])
appconfig.CONFIG_PATH = CFG
appconfig._LAST_GOOD["cfg"] = None
import server  # noqa: E402
import layers.file_catalog as fc  # noqa: E402

TYPES = {t["id"]: t for t in (CFG_DATA.get("intent") or {}).get("types") or []}
STATE = {"gate": "weak-top", "pick": None}
RAG_CALLS, WEB_CALLS, SL_CALLS = [], [], []
RECORDS = {"validity": [], "province": [], "entity": []}

PROFILE = {"activeId": "k1", "children": [{
    "id": "k1", "name": "小明", "grade": "高一", "province": "北京", "city": "北京",
    "district": "海淀区", "role": "", "gender": "", "intention": {}, "potential": "",
    "demo": False,
}]}


def _detect(question, cfg, child=None, agent=None, evidence=None, got_out=None, want_ask=True):
    return copy.deepcopy(TYPES.get("L5")), "模型判定 L5（替身）"


server.detect_intent = _detect

EV = [{"chunk_id": "A1", "title": "选科组合解析",
       "content": "物理类包含物理+化学+生物等六种组合。", "year": "2026"}]


def _fake_rag(q, cfg, rid=None, **kw):
    RAG_CALLS.append({"q": str(q or ""), "agent": kw.get("agent")})
    ev = copy.deepcopy(EV)
    for i, e in enumerate(ev, 1):
        e["id"] = i
    cov = {"status": "full"}
    if STATE.get("pick"):
        cov["pick"] = dict(STATE["pick"])
    return ev, "rag", cov, ev


server.rag_search = _fake_rag


def _fake_llm_complete(*a, **k):
    return ""


def _fake_stream(*a, **k):
    return iter(["替身回答"])


server.llm_complete = _fake_llm_complete
server.llm_stream_iter = _fake_stream


def _fake_web_search(q, cfg, rid="-", provinces=None):
    WEB_CALLS.append({"q": str(q or ""), "official_first":
                      bool((cfg.get("web_search") or {}).get("official_first"))})
    return [{"title": "北京市高考志愿填报通知", "url": "https://jw.beijing.gov.cn/a.html",
             "content": "志愿填报以当年官方通知为准。", "domain": "jw.beijing.gov.cn",
             "tier": "official", "official": True}]


server.websearch.search = _fake_web_search

_orig_vg = server.validity_gate
_orig_pg = server._province_gap
_orig_eg = server._entity_gap


def _spy_vg(q, *a, **k):
    RECORDS["validity"].append(str(q or ""))
    return _orig_vg(q, *a, **k)


def _spy_pg(q, *a, **k):
    RECORDS["province"].append(str(q or ""))
    return _orig_pg(q, *a, **k)


def _spy_eg(q, *a, **k):
    RECORDS["entity"].append(str(q or ""))
    return _orig_eg(q, *a, **k)


server.validity_gate = _spy_vg
server._province_gap = _spy_pg
server._entity_gap = _spy_eg


def prepare(question, extra=None):
    body = {"question": question, "qid": "qa-%d" % int(time.time() * 1000),
            "profile": PROFILE, "session_context": {}}
    body.update(extra or {})
    req = urllib.request.Request(BASE + "/api/prepare",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with OP.open(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def codes_of(d):
    return [t.get("code") for t in (d.get("trace") or [])]


def clear_records():
    RAG_CALLS.clear()
    WEB_CALLS.clear()
    SL_CALLS.clear()
    for v in RECORDS.values():
        v.clear()


def prefix_n(rows, prefixes):
    got = [str(x).split("_")[0] for x in rows]
    return all(p in got for p in prefixes)


SIX = [
    "中等生必须选物理吗？",
    "基础差的学生，选什么组合更容易上本科？",
    "高一年级什么时候定选科最合适？",
    "高二中途还能调整选科吗？",
    "高三体检结果对专业选择影响大吗？",
    "高三志愿填报，“冲稳保”的梯度怎么把握？",
]
ANCHOR = "物理和历史哪个好"


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    orig_shortlist = fc.shortlist
    try:
        print("\n── 1. 六题与锚点题：真实短名单 gate=ok → 不补词 ──")
        ad = CFG_DATA["app"]["entries"]["admission"].get("query_augment") or {}
        check("admission.query_augment：enabled+require_weak+append 配置齐",
              ad.get("enabled") is True and ad.get("require_weak") is True
              and ad.get("append") == SUFFIX and len(ad.get("trigger_words") or []) >= 10,
              json.dumps(ad, ensure_ascii=False)[:180])
        for ent in ("policy", "learning"):
            qa2 = (CFG_DATA["app"]["entries"].get(ent) or {}).get("query_augment") or {}
            check("%s.query_augment 默认关，不受 admission 影响" % ent,
                  qa2.get("enabled") is not True, json.dumps(qa2, ensure_ascii=False)[:120])
        trig = [str(w) for w in (ad.get("trigger_words") or [])]
        for q in SIX:
            st = {}
            rows = fc.shortlist(q, "admission", CFG_DATA, stats=st)
            check("短名单 gate=ok：%s" % q[:14], st.get("gate") == "ok" and len(rows or []) >= 10,
                  json.dumps(st, ensure_ascii=False))
        st5 = {}
        rows5 = fc.shortlist(SIX[4], "admission", CFG_DATA, stats=st5)
        check("题5 原始 top20 含 06-095/06-096（色弱/色盲明细不被挤出）",
              prefix_n(rows5, ["06-095", "06-096"]), str(rows5[:20]))
        st6 = {}
        rows6 = fc.shortlist(SIX[5], "admission", CFG_DATA, stats=st6)
        check("题6 原始 top20 含 04-038/04-040/04-046（志愿文件不被挤出）",
              prefix_n(rows6, ["04-038", "04-040", "04-046"]), str(rows6[:20]))
        sta = {}
        rowsa = fc.shortlist(ANCHOR, "admission", CFG_DATA, stats=sta)
        check("锚点题原始前五仍是 01-001/02-012/04-029/04-030/05-051",
              sta.get("gate") == "ok"
              and [str(x).split("_")[0] for x in rowsa[:5]]
              == ["01-001", "02-012", "04-029", "04-030", "05-051"],
              str(rowsa[:6]))
        for q in SIX + [ANCHOR]:
            clear_records()
            d = prepare(q, {"entry": "admission"})
            cd = codes_of(d)
            rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
            check("prepare 原始问句不补词、无 W-11：%s" % q[:14],
                  "W-11" not in cd and SUFFIX not in rq and rq == q,
                  "rag=%r codes=%s" % (rq, cd))
        for q in SIX[1:]:
            check("题面自带触发词，不会再补：%s" % q[:14],
                  any(w in q for w in trig), str(trig)[:160])

        print("\n── 2. 升学政策入口：区名拼进检索，W-11 不抢区名 ──")
        clear_records()
        pq = "四证里的在京务工就业材料要社保缴到什么时候？"
        d = prepare(pq, {"entry": "policy",
                         "session_slots": {"district": "海淀区", "stage": "小升初"}})
        rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
        vgs = RECORDS["validity"]
        check("policy 检索问句含会话区「海淀区」且无高中选科锚点",
              "海淀区" in rq and SUFFIX not in rq and "W-11" not in codes_of(d),
              "rag=%r codes=%s" % (rq, codes_of(d)))
        check("policy 的 validity_gate/search_query 也保留区名、不被补词改写",
              bool(vgs) and all("海淀区" in x and SUFFIX not in x for x in vgs)
              and vgs[-1] == rq, "validity=%s rag=%r" % (vgs, rq))

        print("\n── 3. 只有弱短名单才补词（W-11）──")
        _orig_sl = fc.shortlist

        def _fake_shortlist(question, agent, cfg, stats=None):
            SL_CALLS.append({"q": str(question or ""), "agent": agent})
            if isinstance(stats, dict):
                stats["gate"] = STATE["gate"]
            return []

        fc.shortlist = _fake_shortlist
        q1 = SIX[0]
        for g in ("weak-top", "too-few-hits", "core-only", "catalog-empty", "scope-empty"):
            STATE["gate"] = g
            clear_records()
            d = prepare(q1, {"entry": "admission"})
            rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
            w11 = [t for t in (d.get("trace") or []) if t.get("code") == "W-11"]
            check("弱 gate=%s → W-11，rag_query 补「（高中选科）」" % g,
                  "W-11" in codes_of(d) and rq == q1 + SUFFIX
                  and bool(w11) and g in (w11[0].get("text") or "")
                  and bool(SL_CALLS), "rag=%r codes=%s" % (rq, codes_of(d)))
        for g in ("ok", "small-scope"):
            STATE["gate"] = g
            clear_records()
            d = prepare(q1, {"entry": "admission"})
            rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
            check("gate=%s → 不补词、无 W-11" % g,
                  "W-11" not in codes_of(d) and rq == q1,
                  "rag=%r codes=%s" % (rq, codes_of(d)))
        # fs.enabled=false → 不做预检、不补
        off_fs = copy.deepcopy(CFG_DATA)
        off_fs["rag"]["file_select"]["enabled"] = False
        write_cfg(off_fs)
        STATE["gate"] = "weak-top"
        clear_records()
        d = prepare(q1, {"entry": "admission"})
        rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
        check("file_select.enabled=false → 不预检、不补词、无 W-11",
              "W-11" not in codes_of(d) and rq == q1 and not SL_CALLS,
              "rag=%r codes=%s sl=%d" % (rq, codes_of(d), len(SL_CALLS)))
        # query_augment.enabled=false → 不补
        off_qa = copy.deepcopy(CFG_DATA)
        off_qa["app"]["entries"]["admission"]["query_augment"]["enabled"] = False
        write_cfg(off_qa)
        STATE["gate"] = "weak-top"
        clear_records()
        d = prepare(q1, {"entry": "admission"})
        rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
        check("admission.query_augment.enabled=false → 不补词、无 W-11",
              "W-11" not in codes_of(d) and rq == q1 and not SL_CALLS,
              "rag=%r codes=%s" % (rq, codes_of(d)))
        # require_weak=false → 即使 gate=ok 也补
        loose = copy.deepcopy(CFG_DATA)
        loose["app"]["entries"]["admission"]["query_augment"]["require_weak"] = False
        write_cfg(loose)
        STATE["gate"] = "ok"
        clear_records()
        d = prepare(q1, {"entry": "admission"})
        rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
        check("require_weak=false → gate=ok 也补词（开关仍有效）",
              "W-11" in codes_of(d) and rq == q1 + SUFFIX,
              "rag=%r codes=%s" % (rq, codes_of(d)))
        write_cfg(CFG_DATA)
        STATE["gate"] = "weak-top"

        print("\n── 4. 补词只进 rag_query；下游仍吃规范 search_query ──")
        # 临时清空触发词，让 Q5 在强制弱 gate 下也能走到补词分支
        iso = copy.deepcopy(CFG_DATA)
        iso["app"]["entries"]["admission"]["query_augment"]["trigger_words"] = []
        ws = iso["web_search"]
        ws["enabled"] = False
        ws["on_answer_no"] = False
        ws["on_answer_partial"] = False
        ws["on_province_gap"] = True
        ws["on_entity_gap"] = True
        ws["on_pick_rule"] = False
        write_cfg(iso)
        q5 = SIX[4]
        STATE["pick"] = {"mode": "model", "answerable": "full", "n": 1, "reason": "ok"}
        clear_records()
        d = prepare(q5, {"entry": "admission"})
        rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
        vgs, pgs, egs = RECORDS["validity"], RECORDS["province"], RECORDS["entity"]
        check("强制弱 gate + 无触发词 → W-11 补词只进 rag_query",
              "W-11" in codes_of(d) and rq == q5 + SUFFIX,
              "rag=%r codes=%s" % (rq, codes_of(d)))
        check("validity_gate 吃规范问句（无补词锚点）",
              bool(vgs) and all(SUFFIX not in x and x == q5 for x in vgs), str(vgs))
        check("_province_gap 吃规范问句（无补词锚点）",
              bool(pgs) and all(SUFFIX not in x and x == q5 for x in pgs), str(pgs))
        check("_entity_gap 吃规范问句（无补词锚点）",
              bool(egs) and all(SUFFIX not in x and x == q5 for x in egs), str(egs))

        # answer-no 联网：web_query 必须仍是原问句，而 rag_query 已补词
        wn = copy.deepcopy(iso)
        wn["web_search"]["enabled"] = True
        wn["web_search"]["api_key"] = "test-key"
        wn["web_search"]["serper_api_key"] = "test-key"
        wn["web_search"]["on_answer_no"] = True
        wn["web_search"]["on_province_gap"] = False
        wn["web_search"]["on_entity_gap"] = False
        wn["web_search"]["policy_only"] = True
        write_cfg(wn)
        q6 = SIX[5]
        STATE["pick"] = {"mode": "model", "answerable": "no", "n": 0, "reason": "不可答"}
        clear_records()
        orig_need = server._policy_need
        server._policy_need = lambda *a, **k: True
        try:
            d = prepare(q6, {"entry": "admission"})
        finally:
            server._policy_need = orig_need
        rq = RAG_CALLS[-1]["q"] if RAG_CALLS else ""
        wq = WEB_CALLS[-1]["q"] if WEB_CALLS else ""
        vgs = RECORDS["validity"]
        check("answer-no 联网：W-01 触发，web_query=原问句（不带补词）",
              "W-11" in codes_of(d) and "W-01" in codes_of(d) and bool(WEB_CALLS)
              and wq == q6 and rq == q6 + SUFFIX,
              "rag=%r web=%r codes=%s" % (rq, wq, codes_of(d)))
        check("联网轮 validity_gate 同样吃原问句",
              bool(vgs) and all(x == q6 and SUFFIX not in x for x in vgs), str(vgs))
        STATE["pick"] = None
    finally:
        fc.shortlist = orig_shortlist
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
    print("✅ 入口检索补词收窄 + rag_query 隔离 %d 项全部通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())