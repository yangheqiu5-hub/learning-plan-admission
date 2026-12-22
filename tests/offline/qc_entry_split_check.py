#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双智能体入口 + 通用入口多维度拆分 离线验收（ADR-0085）。

用法：python qc_entry_split_check.py（离线、无参数；模型/检索用替身，不联网）
覆盖：
  1. 专家收窄：只启用 learning/admission/general；对外名 高中选科/学科规划
        2. 入口即路由（ADR-0097）：选了入口直接锁入口专家、不判领域、不弹引导卡；query_augment 按入口补检索锚点
  3. 通用入口拆分：拆分判定 → 两路各自 kb_scope 检索 → 证据合并全局编号（去重）
  4. DEEP / ask_round>0 不拆
  5. chat/stream 子答案 → 分节汇总 → 保真重试 → 原样拼接降级 → 子答案失败回退单链路
"""
import copy
import io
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
CFG = os.path.join(TMP, "entry-split-cfg.json")
PORT = 8792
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
    # 路由用 rule（不调模型）；拆分开关开；联网关（避免测试触网）
    cfg.setdefault("routing", {})["mode"] = "rule"
    ic = cfg.setdefault("intent", {})
    ic.setdefault("consult", {})["default_mode"] = "off"
    ic.setdefault("split", {})["enabled"] = True
    (cfg.get("web_search") or {})["enabled"] = False
    cfg.setdefault("rag", {})["enabled"] = True
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return cfg


CFG_DATA = prep_cfg()
os.environ["QC_SKIP_OPEN"] = "1"
appconfig = __import__("core.config", fromlist=["config"])
appconfig.CONFIG_PATH = CFG
appconfig._LAST_GOOD["cfg"] = None
import server  # noqa: E402
from core.plugins import load_experts  # noqa: E402

TYPES = {t["id"]: t for t in (CFG_DATA.get("intent") or {}).get("types") or []}
STATE = {
    "split": "split",
    "asm": "ok",
    "asm_calls": 0,
    "sub_calls": 0,
    "split_calls": 0,
    "stream_calls": 0,
    "fail_sub": False,
    "compact_never": False,
    "sub_max_seen": 0,
    "asm_max_seen": 0,
    "rag_pick": {},
    "last_rag_query": "",
}


def _detect(question, cfg, child=None, agent=None, evidence=None, got_out=None, want_ask=True):
    return copy.deepcopy(TYPES.get("L5")), "模型判定 L5（置信 0.90，一致）"


server.detect_intent = _detect

# ── 拆分判定模型替身（真实解析逻辑走 layers.intake.split） ──────────
import layers.intake.split as split_mod  # noqa: E402


def _fake_split_complete(m2, msgs, max_tokens=500, temperature=0, timeout=25):
    STATE["split_calls"] += 1
    if STATE["split"] == "split":
        return json.dumps({"split": True, "subs": [
            {"agent": "learning", "query": "高一数学怎么提高成绩"},
            {"agent": "admission", "query": "选科物理化学要不要一起选"},
        ]}, ensure_ascii=False)
    if STATE["split"] == "bad":
        return "不是 JSON"
    return '{"split": false}'


split_mod._complete_with = _fake_split_complete

# ── 检索替身：按 agent 返回各自 kb_scope 证据（含一个共享 chunk 用于去重） ──
EV_LEARN = [
    {"chunk_id": "L1", "title": "数学学习方法", "content": "每天 30 分钟数学练习最容易坚持。"},
    {"chunk_id": "S1", "title": "通用总纲", "content": "学业规划总纲。"},
]
EV_ADM = [
    {"chunk_id": "A1", "title": "选科政策文件", "content": "物化组合覆盖率 96%，多数理工专业要求物理化学。"},
    {"chunk_id": "S1", "title": "通用总纲", "content": "学业规划总纲。"},
]


def _fake_rag(q, cfg, rid=None, **kw):
    STATE["last_rag_query"] = str(q or "")
    ag = kw.get("agent")
    ev = copy.deepcopy(EV_ADM if ag == "admission" else EV_LEARN)
    for i, e in enumerate(ev, 1):
        e["id"] = i
    cov = {"status": "full"}
    if STATE.get("rag_pick"):
        cov["pick"] = dict(STATE["rag_pick"])
    return ev, "rag", cov, ev


server.rag_search = _fake_rag

# ── 生成模型替身（llm_complete / llm_stream_iter） ──────────────────
def _fake_llm_complete(cfg, messages, max_tokens=1200, temperature=0.3, timeout=None):
    sys_msg = (messages[0].get("content") or "") if messages else ""
    user_msg = (messages[-1].get("content") or "") if messages else ""
    if "多领域问题的其中一路" in sys_msg:
        STATE["sub_calls"] += 1
        STATE["sub_max_seen"] = max(STATE["sub_max_seen"], int(max_tokens or 0))
        if STATE["fail_sub"]:
            raise RuntimeError("sub-answer model down")
        if "数学" in user_msg:
            return "每天 30 分钟数学练习 [1]"
        return "物化组合覆盖率 96% [3]"
    if "组装成结构清晰的答复" in sys_msg:
        STATE["asm_calls"] += 1
        STATE["asm_max_seen"] = max(STATE["asm_max_seen"], int(max_tokens or 0))
        full = ("您的问题涉及学科规划和高中选科，下面分两部分说明。\n\n"
                "## 学科规划\n\n每天 30 分钟数学练习 [1]\n\n"
                "## 高中选科\n\n物化组合覆盖率 96% [3]")
        if STATE["asm"] == "ok":
            return full
        if STATE["asm"] == "flaky":
            if STATE["asm_calls"] == 1:
                return "您的问题涉及学科规划和高中选科，下面分两部分说明。"
            return full
        return "这个问题比较复杂，建议您按部就班。"
    return ""


def _fake_stream(cfg, messages):
    STATE["stream_calls"] += 1
    return iter(["标准兜底回答"])


server.llm_complete = _fake_llm_complete
server.llm_stream_iter = _fake_stream

# 联网替身（拆分路省份缺口白名单用）
WEB_CALLS = {"n": 0}


def _fake_web_search(q, cfg, rid="-", provinces=None):
    WEB_CALLS["n"] += 1
    return [{
        "title": "河北省2026年高考选科模式", "url": "https://www.hebeea.edu.cn/a.html",
        "content": "河北省实行 3+1+2 选科模式。", "domain": "www.hebeea.edu.cn",
        "tier": "official", "official": True,
    }]


server.websearch.search = _fake_web_search


def prepare(question, extra=None):
    body = {"question": question, "qid": "es-%d" % int(time.time() * 1000),
            "profile": PROFILE, "session_context": {}}
    body.update(extra or {})
    req = urllib.request.Request(BASE + "/api/prepare",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with OP.open(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def chat_stream(body):
    req = urllib.request.Request(BASE + "/api/chat/stream",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with OP.open(req, timeout=30) as r:
        raw = r.read().decode("utf-8", "replace")
    text, done = "", False
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln.startswith("data:"):
            continue
        try:
            obj = json.loads(ln[5:].strip())
        except Exception:
            continue
        if obj.get("t"):
            text += obj["t"]
        if obj.get("done"):
            done = True
    return text, done


PROFILE = {"activeId": "k1", "children": [{
    "id": "k1", "name": "小明", "grade": "高一", "province": "北京", "city": "北京",
    "district": "海淀区", "role": "", "gender": "", "intention": {}, "potential": "",
    "demo": False,
}]}


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # ── 1. 专家收窄与对外名 ─────────────────────────────────────
        print("\n── 1. 专家收窄与对外名 ──")
        exps = load_experts(cfg=CFG_DATA)
        ids = [a["id"] for a in exps]
        check("只启用 learning/policy/admission/general",
              ids == ["learning", "policy", "admission", "general"], str(ids))
        check("general 保持末位兜底", ids[-1] == "general", str(ids))
        names = {a["id"]: a.get("display_name") for a in exps}
        check("display_name：升学政策/高中选科/学科规划",
              names.get("policy") == "升学政策" and names.get("admission") == "高中选科"
              and names.get("learning") == "学科规划", str(names))
        he = server._health_entries(CFG_DATA)
        check("health entries 下发三个入口 + 文案 + 分组/常用标记",
              [e["id"] for e in he] == ["policy", "admission", "learning"]
              and he[0]["name"] == "升学政策" and he[1]["name"] == "高中选科"
              and he[2]["name"] == "学科规划"
              and len(he[0].get("examples") or []) >= 3
              and he[0].get("group") == "升学政策" and he[0].get("featured") is True
              and he[0].get("report") is False and he[1].get("report") is True,
              json.dumps(he, ensure_ascii=False)[:200])

        # ── 2. 入口即路由（ADR-0097：不再判领域、不弹他领域引导卡）─────
        print("── 2. 入口即路由（不判领域、不弹引导卡）──")
        STATE["split"] = "none"
        ROUTE_CALLS = {"n": 0}
        _orig_route = server.route_agent_ex

        def _counting_route(*a, **k):
            ROUTE_CALLS["n"] += 1
            return _orig_route(*a, **k)

        server.route_agent_ex = _counting_route
        try:
            d = prepare("数学总粗心怎么办", {"entry": "admission"})
            check("入口=高中选科 + 学科题 → 直接锁 admission（不再弹引导卡）",
                  d.get("agent", {}).get("id") == "admission"
                  and d.get("agent", {}).get("name") == "高中选科"
                  and not d.get("entry_switch") and not d.get("entry_hint")
                  and d.get("answer_mode") != "entry_switch",
                  json.dumps({k: d.get(k) for k in ("agent", "entry_switch", "entry_hint")},
                             ensure_ascii=False)[:180])
            check("入口已选 → 不调领域路由（route_agent_ex 零次）",
                  ROUTE_CALLS["n"] == 0, "calls=%d" % ROUTE_CALLS["n"])
            check("入口 trace 记「方式=entry」且无 R-03",
                  any("→ entry（" in (t.get("text") or "") for t in (d.get("trace") or []))
                  and "R-03" not in [t.get("code") for t in (d.get("trace") or [])],
                  json.dumps(d.get("trace"), ensure_ascii=False)[:200])
            # ADR-0099：W-11 收窄为「弱短名单才补」。本句虽无选科字眼，但
            # shortlist 对 admission 返回 gate=ok，因此不补词、不记 W-11。
            check("无选科字眼但短名单 gate=ok → 不补词、不记 W-11（ADR-0099）",
                  "（高中选科）" not in (STATE.get("last_rag_query") or "")
                  and STATE.get("last_rag_query") == "数学总粗心怎么办"
                  and "W-11" not in [t.get("code") for t in (d.get("trace") or [])],
                  "query=%s trace=%s" % (STATE.get("last_rag_query"),
                                         json.dumps(d.get("trace"), ensure_ascii=False)))

            d = prepare("选科物理和化学要不要一起选", {"entry": "admission"})
            check("问题已含「选科」→ 不补锚点（不重复污染检索词）",
                  "（高中选科）" not in (STATE.get("last_rag_query") or "")
                  and d.get("agent", {}).get("id") == "admission",
                  str(STATE.get("last_rag_query"))[:80])

            n_before = ROUTE_CALLS["n"]
            d = prepare("数学总粗心怎么办", {"entry": "admission", "entry_force": True})
            check("entry_force 兼容解析但不改行为（同锁 admission、无引导卡）",
                  d.get("agent", {}).get("id") == "admission"
                  and not d.get("entry_switch") and ROUTE_CALLS["n"] == n_before,
                  json.dumps(d.get("agent"), ensure_ascii=False))

            d = prepare("数学总粗心怎么办", {"entry": "learning"})
            check("入口=学科规划 + 学法题 → 锁 learning、无引导卡",
                  d.get("agent", {}).get("id") == "learning"
                  and d.get("agent", {}).get("name") == "学科规划"
                  and not d.get("entry_switch"), json.dumps(d.get("agent"), ensure_ascii=False))

            d = prepare("帮我安排学习计划", {"entry": "admission"})
            check("入口内无论路由落哪 → 仍锁 admission、不弹引导",
                  d.get("agent", {}).get("id") == "admission"
                  and not d.get("entry_switch"), json.dumps(d.get("agent"), ensure_ascii=False))

            n_before = ROUTE_CALLS["n"]
            d = prepare("数学总粗心怎么办", {"entry": "career"})
            check("非法 entry 忽略，回落自动路由（路由调用恢复）",
                  d.get("agent", {}).get("id") == "learning" and not d.get("entry_hint")
                  and not d.get("entry_switch") and ROUTE_CALLS["n"] == n_before + 1,
                  json.dumps(d.get("agent"), ensure_ascii=False))
        finally:
            server.route_agent_ex = _orig_route

        # ── 升学政策入口（2026-12-18；ADR-0097 起入口即路由）──────────
        d = prepare("东城区幼升小怎么报名", {"entry": "policy"})
        check("入口=升学政策 + 升学政策题 → 锁 policy、无引导卡",
              d.get("agent", {}).get("id") == "policy"
              and d.get("agent", {}).get("name") == "升学政策"
              and not d.get("entry_switch"),
              json.dumps(d.get("agent"), ensure_ascii=False)[:160])
        check("query_augment 按入口独立配置：policy 未开 → 不补高中选科锚点",
              "（高中选科）" not in (STATE.get("last_rag_query") or ""),
              str(STATE.get("last_rag_query"))[:80])
        d = prepare("选科物理和化学要不要一起选", {"entry": "policy"})
        check("升学政策入口内问选科 → 仍按入口 policy 答（ADR-0097 去掉引导卡）",
              d.get("agent", {}).get("id") == "policy"
              and not d.get("entry_switch")
              and d.get("answer_mode") != "entry_switch",
              json.dumps({k: d.get(k) for k in ("agent", "entry_switch")},
                         ensure_ascii=False)[:180])

        # ── P1 检索查询拼会话区（2026-12-18 日志回归）──────────────
        STATE["last_rag_query"] = ""
        prepare("四证里的在京务工就业材料要社保缴到什么时候？",
                {"entry": "policy", "session_slots": {"district": "海淀区", "stage": "小升初"}})
        check("P1 问句无区 + 会话区海淀 → 检索查询含「海淀区」",
              "海淀区" in (STATE.get("last_rag_query") or ""),
              str(STATE.get("last_rag_query"))[:60])

        # ── P2 入口内不触发 R-02 范围门（2026-12-18 日志回归）──────
        _exps = {a["id"]: a for a in load_experts(cfg=CFG_DATA)}
        _orig_route = server.route_agent_ex
        server.route_agent_ex = lambda *a, **k: (
            _exps.get("general"), "model", "桩：模型判 general 且跑题", False)
        try:
            d = prepare("社保中间断缴一个月还能补救吗？", {"entry": "policy"})
            check("P2 入口内 scope=false → 不拒答、锁 policy",
                  not d.get("out_of_scope")
                  and (d.get("agent") or {}).get("id") == "policy",
                  json.dumps({k: d.get(k) for k in ("out_of_scope", "agent")},
                             ensure_ascii=False)[:140])
            d = prepare("社保中间断缴一个月还能补救吗？", {})
            check("P2 通用入口 scope=false → 仍走范围门（对照）",
                  d.get("out_of_scope") is True, str(d.get("out_of_scope")))
        finally:
            server.route_agent_ex = _orig_route

        d = prepare("选科怎么选", {"entry": "admission", "flow": "consult"})
        check("入口 + DEEP（同领域题）：flow=consult 且仍锁 admission",
              d.get("flow") == "consult" and d.get("agent", {}).get("id") == "admission"
              and not d.get("entry_switch"),
              "flow=%s agent=%s" % (d.get("flow"), d.get("agent", {}).get("id")))

        # ── 3. 通用入口拆分判定与证据合并 ──────────────────────────
        print("\n── 3. 通用入口拆分（prepare） ──")
        STATE["split"] = "split"
        STATE["split_calls"] = 0
        d = prepare("高一数学怎么学，物化要不要一起选")
        sp = d.get("split") or []
        check("拆分响应 2 路，顺序 learning/admission",
              len(sp) == 2 and sp[0]["agent"]["id"] == "learning"
              and sp[1]["agent"]["id"] == "admission", str([x["agent"]["id"] for x in sp]))
        ev = d.get("evidence") or []
        check("合并证据全局编号连续且去重（3 段：L1/S1/A1）",
              [e.get("id") for e in ev] == [1, 2, 3]
              and len({e.get("chunk_id") for e in ev}) == 3,
              str([(e.get("id"), e.get("chunk_id")) for e in ev]))
        check("两路保留各自 evidence 子集（共享段引用同一全局 id）",
              [e["id"] for e in sp[0]["evidence"]] == [1, 2]
              and [e["id"] for e in sp[1]["evidence"]] == [3, 2],
              str([[e["id"] for e in x["evidence"]] for x in sp]))
        check("顶层兼容字段取主路 + answer_mode=multi",
              d.get("agent", {}).get("id") == "learning"
              and d.get("agent", {}).get("name") == "学科规划"
              and d.get("answer_mode") == "multi" and d.get("flow") == "direct",
              json.dumps({k: d.get(k) for k in ("agent", "answer_mode", "flow")}, ensure_ascii=False)[:160])
        codes = [t.get("code") for t in d.get("trace") or []]
        check("trace 含 D-01 / D-02", "D-01" in codes and codes.count("D-02") == 2, str(codes))
        check("拆分判定只调一次", STATE["split_calls"] == 1, str(STATE["split_calls"]))

        # 不拆：判定返回 false → 走现有单链路
        STATE["split"] = "none"
        STATE["split_calls"] = 0
        d = prepare("数学总粗心怎么办")
        check("单领域不拆（无 split 字段）", "split" not in d
              and d.get("agent", {}).get("id") == "learning",
              json.dumps({k: d.get(k) for k in ("agent", "split")}, ensure_ascii=False)[:120])
        check("判定调了一次（false 也算判过）", STATE["split_calls"] == 1, str(STATE["split_calls"]))

        # 判定乱码 → 不拆
        STATE["split"] = "bad"
        d = prepare("数学总粗心怎么办")
        check("判定乱码按不拆处理", "split" not in d, str(d.get("split")))

        # DEEP 问诊不拆（且不调用拆分判定）
        STATE["split"] = "split"
        STATE["split_calls"] = 0
        d = prepare("选科怎么选", {"flow": "consult"})
        check("DEEP 问诊不拆、不调判定",
              d.get("flow") == "consult" and "split" not in d and STATE["split_calls"] == 0,
              "flow=%s calls=%s" % (d.get("flow"), STATE["split_calls"]))

        # ask_round>0 不拆
        STATE["split_calls"] = 0
        d = prepare("选科怎么选", {"ask_round": 1, "prev_agent": "admission"})
        check("ask_round>0 不拆、不调判定",
              "split" not in d and STATE["split_calls"] == 0,
              "calls=%s" % STATE["split_calls"])

        # ── 4. chat/stream：子答案 → 汇总 → 保真 ───────────────────
        print("\n── 4. chat/stream 拆分生成 ──")
        STATE["split"] = "split"
        d = prepare("高一数学怎么学，物化要不要一起选")
        sp = d.get("split") or []
        base_body = {
            "qid": "es-stream-1", "question": "高一数学怎么学，物化要不要一起选",
            "agent_id": d["agent"]["id"], "slots": d.get("slots") or {},
            "evidence": d.get("evidence") or [], "coverage": d.get("coverage") or {},
            "gate": d.get("gate") or {}, "kind": d.get("kind") or "GENERAL",
            "profile": PROFILE, "profile_mask": [], "answer_mode": d.get("answer_mode"),
            "answer_note": "", "flow": "direct", "messages": [], "ask_round": 0,
            "split": sp,
        }

        STATE.update(asm="ok", asm_calls=0, sub_calls=0, fail_sub=False)
        text, done = chat_stream(dict(base_body, qid="es-stream-ok"))
        check("汇总成功：分节含两路子答案与引用",
              done and "## 学科规划" in text and "## 高中选科" in text
              and "30 分钟" in text and "96%" in text and "[1]" in text and "[3]" in text,
              "done=%s text=%s" % (done, text[:120]))
        check("子答案调 2 次 + 汇总调 1 次",
              STATE["sub_calls"] == 2 and STATE["asm_calls"] == 1,
              "sub=%s asm=%s" % (STATE["sub_calls"], STATE["asm_calls"]))
        check("token 预算：汇总上限 ≥ 2×子答案上限+800",
              STATE["sub_max_seen"] >= 400
              and STATE["asm_max_seen"] >= 2 * STATE["sub_max_seen"] + 800,
              "sub_max=%s asm_max=%s" % (STATE["sub_max_seen"], STATE["asm_max_seen"]))

        STATE.update(asm="flaky", asm_calls=0, sub_calls=0)
        text, done = chat_stream(dict(base_body, qid="es-stream-retry"))
        check("保真缺失 → 重试一次后通过（汇总调 2 次）",
              done and STATE["asm_calls"] == 2
              and "30 分钟" in text and "96%" in text,
              "asm=%s text=%s" % (STATE["asm_calls"], text[:80]))

        STATE.update(asm="bad", asm_calls=0, sub_calls=0)
        text, done = chat_stream(dict(base_body, qid="es-stream-fallback"))
        check("两次仍缺 → 原样拼接子答案降级",
              done and "下面分部分说明" in text and "## 学科规划" in text
              and "## 高中选科" in text and "每天 30 分钟数学练习 [1]" in text
              and "物化组合覆盖率 96% [3]" in text,
              "done=%s text=%s" % (done, text[:120]))
        check("降级前汇总仍尝试 2 次", STATE["asm_calls"] == 2, str(STATE["asm_calls"]))

        # 子答案失败 → 回退标准单链路
        STATE.update(asm="ok", asm_calls=0, sub_calls=0, fail_sub=True, stream_calls=0)
        text, done = chat_stream(dict(base_body, qid="es-stream-subfail"))
        check("子答案失败 → 回退标准流（llm_stream_iter 被调用）",
              done and STATE["stream_calls"] >= 1 and "标准兜底回答" in text,
              "stream=%s text=%s" % (STATE["stream_calls"], text[:80]))

        # 非拆分请求仍走标准流（回归）
        STATE.update(asm="ok", asm_calls=0, sub_calls=0, fail_sub=False, stream_calls=0)
        text, done = chat_stream(dict(base_body, qid="es-stream-normal", split=None))
        check("无 split 请求走标准流",
              done and STATE["stream_calls"] >= 1 and STATE["sub_calls"] == 0,
              "stream=%s sub=%s" % (STATE["stream_calls"], STATE["sub_calls"]))
        # ── 5. 保真写法归一 & 拆分路省份缺口联网白名单 ──────────────
        print("── 5. 保真归一 / 拆分路省份联网 ──")
        from layers.compose import split as compose_split_mod
        check("保真：千分位/全角写法归一不算缺失",
              compose_split_mod.fidelity_missing(["共 1,000 人，占比 88%"], "共 1000 人，占比 88%") == [])
        check("保真：88% 改写成约九成仍判缺失（数字精度原样保留口径）",
              compose_split_mod.fidelity_missing(["占比 88%"], "占比约九成") == ["88%"])

        cfg2 = copy.deepcopy(CFG_DATA)
        ws = cfg2.setdefault("web_search", {})
        ws.update({"enabled": True, "provider": "tavily", "api_key": "test-key",
                   "on_province_gap": True, "province_gap_full_only": True})
        child = PROFILE["children"][0]
        subs2 = [{"agent": "learning", "query": "高一数学怎么学"},
                 {"agent": "admission", "query": "河北2026年选科模式是什么"}]
        STATE["rag_pick"] = {}
        WEB_CALLS["n"] = 0
        res = server._prepare_split_response(cfg2, "es-web1", "高一数学怎么学，河北2026年选科模式是什么",
                                             "q", child, [], subs2, "")
        ev1 = (res or {}).get("split") or []
        adm_ev = ev1[1]["evidence"] if len(ev1) > 1 else []
        adm_web = [e for e in adm_ev if e.get("web")]
        codes_w = [t.get("code") for t in (res or {}).get("trace") or []]
        check("拆分路省份缺口联网：admission 路补到官方 web 证据并挂 links",
              bool(adm_web) and adm_web[0].get("tier") == "official"
              and adm_web[0].get("source") == "web:www.hebeea.edu.cn"
              and (adm_web[0].get("links") or [{}])[0].get("url") == "https://www.hebeea.edu.cn/a.html",
              json.dumps(adm_web, ensure_ascii=False)[:160])
        check("拆分路省份联网证据并入全局合并证据且编号连续",
              [e.get("id") for e in (res or {}).get("evidence") or []]
              == list(range(1, len((res or {}).get("evidence") or []) + 1))
              and any(e.get("web") for e in (res or {}).get("evidence") or []))
        check("learning 路不触发联网（无省份）", not any(e.get("web") for e in ev1[0]["evidence"]))
        check("trace 记 W-01 且联网只调一次",
              "W-01" in codes_w and WEB_CALLS["n"] == 1,
              "codes=%s calls=%s" % (codes_w, WEB_CALLS["n"]))

        STATE["rag_pick"] = {"province_ok": True, "answerable": "full"}
        WEB_CALLS["n"] = 0
        res2 = server._prepare_split_response(cfg2, "es-web2", "高一数学怎么学，河北2026年选科模式是什么",
                                              "q", child, [], subs2, "")
        codes_w2 = [t.get("code") for t in (res2 or {}).get("trace") or []]
        check("本地够用（province_ok=true 且 answerable=full）→ W-06 不联网",
              WEB_CALLS["n"] == 0 and "W-06" in codes_w2,
              "calls=%s codes=%s" % (WEB_CALLS["n"], codes_w2))
        STATE["rag_pick"] = {}
    finally:
        srv.shutdown()
        srv.server_close()

    print()
    if FAIL:
        print("失败 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        return 1
    print("全部通过（%d 项断言）" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
