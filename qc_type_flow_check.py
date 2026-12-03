#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""题型分流问诊（ADR-0045）：L5/L2 进剧本问诊，L1/L3/L4 走标准流直答。

用法：python qc_type_flow_check.py（离线、无参数；进程内起服务，端口 8793）
前提：仓库根可导入；.qc_tmp/ 可写；模型用替身（server.detect_intent / llm_stream_iter
打桩），不改写仓库 config.json；桥接未起时检索走 mock 降级，不影响 flow 断言。
断言（M1 分流面）：
  prepare：L5/L2→问诊官=consult；L1/L3/L4→问诊官=F-04 direct；非问诊官任意型=direct 无码；
           词根兜底/判定异常=F-04 direct；ask_round>0 锚定 consult；强制 consult+L4=F-04 direct。
  chat：L5 auto=剧本进 prompt；L4 auto=标准流 prompt；ask_round>0+L4=剧本进 prompt（锚定）。
断言（M2 报告链，ADR-0045 直答版）：
  盘点：一轮 ≤3 条硬卡（替身给 5 条只留 3）；report_round≥2 封顶不再出补问；
  生成：直答版同为九板块（format=consult + md_body），主题进生成 prompt；
        桥接降级时回退会话证据（不拿 mock 资料当真证据）。
"""
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import core.config as appconfig
import server

TMP = os.path.join(ROOT, ".qc_tmp")
CFG = os.path.join(TMP, "type-flow-cfg.json")
ORIG = appconfig.CONFIG_PATH
PORT = 8793
BASE = "http://127.0.0.1:%d" % PORT
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
FAIL = []
OK = []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print("✅ %s" % name)
    else:
        FAIL.append(name)
        print("❌ %s %s" % (name, detail))


def prep_cfg():
    os.makedirs(TMP, exist_ok=True)
    cfg = json.load(open(ORIG, encoding="utf-8"))
    app = cfg.setdefault("app", {})
    app["host"] = "127.0.0.1"
    app["share_pin"] = ""
    llm = cfg.setdefault("llm", {})
    llm["enabled"] = True
    llm["api_key"] = "test-key"
    llm["base_url"] = "http://127.0.0.1:7899/v1"
    llm["model"] = "test-model"
    (llm.get("fallback") or {})["enabled"] = False
    rag = cfg.setdefault("rag", {})
    rag["enabled"] = True
    # 检索实验开关全关：走最短降级路径，桥接不在也能稳定出 mock 证据
    for sec, key in ((rag, "category_recall"), (rag, "pick"), (rag, "file_select")):
        (sec.get(key) or {})["enabled"] = False
    rag["type_backfill"] = False
    ic = cfg.setdefault("intent", {})
    (ic.setdefault("consult", {}))["types"] = ["L5", "L2"]
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def stub_intent(tid, why):
    """替身判型：返回 (类型配置, 判定说明)。why 用线上真实文案前缀，
    来源门就是按这些前缀区分模型判定与词根兜底的。"""
    def _detect(question, cfg, child=None, agent=None, **kw):
        for t in (cfg.get("intent") or {}).get("types") or []:
            if t.get("id") == tid:
                return dict(t), why
        return None, why
    return _detect


def prepare(question, extra=None, stub=None):
    if stub:
        server.detect_intent = stub
    body = {"question": question, "qid": "tf-%d" % int(time.time() * 1000),
            "agent": "", "session_context": {}}
    body.update(extra or {})
    req = urllib.request.Request(BASE + "/api/prepare",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with OP.open(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


class FakeLLM:
    """替身模型：记录收到的 messages（看剧本进没进 prompt），回固定文本。"""

    def __init__(self):
        self.last_sys = ""

    def __call__(self, cfg, messages):
        self.last_sys = (messages[0].get("content") or "") if messages else ""
        return iter(["替身回复"])


class FakeReportLLM:
    """替身报告模型：第 1 次调用（盘点）回 JSON，之后（生成）回九板块 md。"""

    def __init__(self, asks_json, md):
        self.asks_json = asks_json
        self.md = md
        self.calls = []

    def __call__(self, cfg, messages, max_tokens=0):
        self.calls.append(messages)
        if len(self.calls) == 1:
            return self.asks_json
        return self.md


def chat(question, stub, fake, extra=None):
    server.detect_intent = stub
    server.llm_stream_iter = fake
    body = {"question": question, "qid": "tf-chat-%d" % int(time.time() * 1000),
            "agent_id": "learning", "evidence": [], "gate": {}, "kind": "GENERAL",
            "slots": {}, "messages": [], "flow": "auto"}
    body.update(extra or {})
    req = urllib.request.Request(BASE + "/api/chat/stream",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with OP.open(req, timeout=60) as r:
        raw = r.read().decode("utf-8", "replace")
    ok = any('"done": true' in ln for ln in raw.splitlines())
    return ok, fake.last_sys


def main():
    prep_cfg()
    appconfig.CONFIG_PATH = CFG
    appconfig._LAST_GOOD["cfg"] = None
    MODEL = "模型判定 %s（置信 0.90，一致）"

    srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # ── prepare 面 ──────────────────────────────────────────
        d = prepare("孩子英语一直掉队，怎么补", stub=stub_intent("L5", MODEL % "L5"))
        check("L5→问诊官 consult", d.get("flow") == "consult" and d.get("intent", {}).get("id") == "L5"
              and isinstance(d.get("consult"), dict),
              "flow=%s intent=%s" % (d.get("flow"), d.get("intent")))

        d = prepare("先补数学还是先补英语", stub=stub_intent("L2", MODEL % "L2"))
        check("L2→问诊官 consult", d.get("flow") == "consult", "flow=%s" % d.get("flow"))

        d = prepare("北京中考体育多少分", stub=stub_intent("L4", MODEL % "L4"))
        codes = [t.get("code") for t in d.get("trace") or []]
        check("L4→问诊官 F-04 direct", d.get("flow") == "direct" and "F-04" in codes
              and d.get("intent", {}).get("id") == "L4",
              "flow=%s codes=%s" % (d.get("flow"), codes))

        d = prepare("孩子上课总走神，是不是专注力有问题", stub=stub_intent("L1", MODEL % "L1"))
        check("L1→问诊官 F-04 direct", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        d = prepare("为啥写作不要天天练", stub=stub_intent("L3", MODEL % "L3"))
        check("L3→问诊官 F-04 direct", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        d = prepare("孩子学围棋还是学编程好", stub=stub_intent("L5", MODEL % "L5"))
        codes = [t.get("code") for t in d.get("trace") or []]
        check("非问诊官任意型 direct 无码", d.get("flow") == "direct" and "F-04" not in codes,
              "flow=%s codes=%s" % (d.get("flow"), codes))

        d = prepare("孩子英语一直掉队，怎么补",
                    stub=stub_intent("L5", "模型不可用，词根命中「怎么」"))
        check("词根兜底 F-04 direct", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        d = prepare("孩子英语一直掉队，怎么补", stub=stub_intent(None, "判定异常（RuntimeError）"))
        check("判定异常 F-04 direct", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        d = prepare("北京中考体育多少分", extra={"ask_round": 1},
                    stub=stub_intent("L4", MODEL % "L4"))
        check("ask_round>0 锚定 consult", d.get("flow") == "consult", "flow=%s" % d.get("flow"))

        d = prepare("北京中考体育多少分", extra={"flow": "consult"},
                    stub=stub_intent("L4", MODEL % "L4"))
        check("强制 consult+L4 仍 F-04 direct", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        # ── chat 面（替身模型看剧本进没进 prompt）────────────────
        fake = FakeLLM()
        ok, sysmsg = chat("孩子英语一直掉队，怎么补", stub_intent("L5", MODEL % "L5"), fake)
        check("chat L5 auto 剧本进 prompt", ok and "时机五律" in sysmsg,
              "done=%s 剧本=%s" % (ok, "时机五律" in sysmsg))

        fake = FakeLLM()
        ok, sysmsg = chat("孩子上课总走神，是不是专注力有问题",
                          stub_intent("L1", MODEL % "L1"), fake)
        check("chat L1 auto 标准流 prompt", ok and "时机五律" not in sysmsg and sysmsg,
              "done=%s" % ok)

        fake = FakeLLM()
        ok, sysmsg = chat("北京中考体育多少分", stub_intent("L4", MODEL % "L4"), fake,
                          extra={"agent_id": "admission"})
        check("chat L4 auto 标准流 prompt", ok and "时机五律" not in sysmsg and sysmsg,
              "done=%s" % ok)

        fake = FakeLLM()
        ok, sysmsg = chat("北京中考体育多少分", stub_intent("L4", MODEL % "L4"), fake,
                          extra={"agent_id": "admission", "ask_round": 1})
        check("chat ask_round>0 锚定剧本", ok and "时机五律" in sysmsg,
              "done=%s 剧本=%s" % (ok, "时机五律" in sysmsg))

        # ── 报告链（ADR-0045 直答版，替身报告模型）────────────────
        import layers.compose.report as report_mod
        llm_complete_orig = report_mod.llm_complete
        fake_rep = FakeReportLLM(
            '{"topic":"英语补差规划","asks":[' + ",".join(
                '{"label":"补问%d","why":"缺板块","rec":"推荐%d"}' % (i, i) for i in range(5)) + ']}',
            "## 一、本次沟通小结\n\n九板块报告正文。")
        report_mod.llm_complete = fake_rep
        body = {"question": "孩子英语掉队怎么补", "qid": "tf-rp-1", "agent_id": "learning",
                "profile": {}, "slots": {}, "report_round": 0, "messages": [
                    {"role": "user", "content": "孩子英语掉队怎么补"},
                    {"role": "assistant", "content": "先说说几年级、掉到什么程度。"}]}
        req = urllib.request.Request(BASE + "/api/report/prepare",
                                     data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with OP.open(req, timeout=60) as r:
            d = json.loads(r.read().decode("utf-8"))
        check("盘点硬卡一轮≤3条", len(d.get("asks") or []) == 3 and d.get("topic") == "英语补差规划"
              and d.get("round") == 1, "asks=%d topic=%s" % (len(d.get("asks") or []), d.get("topic")))

        body["report_round"] = 2
        req = urllib.request.Request(BASE + "/api/report/prepare",
                                     data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with OP.open(req, timeout=60) as r:
            d = json.loads(r.read().decode("utf-8"))
        check("轮次封顶不再出补问", not (d.get("asks") or []),
              "asks=%d" % len(d.get("asks") or []))

        body3 = {"question": "孩子英语掉队怎么补", "qid": "tf-rp-3", "agent_id": "learning",
                 "flow": "direct", "topic": "英语补差规划", "slots": {},
                 "evidence": [{"id": 1, "title": "会话证据", "content": "abc"}],
                 "gate": {}, "kind": "GENERAL", "profile": {}, "messages": [
                     {"role": "user", "content": "孩子英语掉队怎么补"},
                     {"role": "assistant", "content": "英语补差的建议如下。"}]}
        req = urllib.request.Request(BASE + "/api/report",
                                     data=json.dumps(body3, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with OP.open(req, timeout=60) as r:
            d = json.loads(r.read().decode("utf-8"))
        rep = d.get("report") or {}
        gen_prompt = (fake_rep.calls[-1][1].get("content") or "") if len(fake_rep.calls) >= 2 else ""
        check("直答版九板块生成", rep.get("format") == "consult"
              and "## 一、" in (rep.get("md_body") or ""), "format=%s" % rep.get("format"))
        check("主题进生成 prompt", "英语补差规划" in gen_prompt, "prompt=%r" % gen_prompt[:40])
        check("桥接降级回退会话证据", (rep.get("evidence") or [{}])[0].get("title") == "会话证据",
              "ev=%s" % [e.get("title") for e in rep.get("evidence") or []])

        # 问诊版报告同口径重检索：假桥接返回真证据（source=rag）→ 报告证据应换成重检索结果
        # 打桩 server.rag_search（server 用 from ... import 持有引用，改 layers.rag 无效）
        rag_orig = server.rag_search
        try:
            server.rag_search = lambda *a, **k: (
                [{"id": 9, "title": "重检索真证据", "content": "九板块政策依据", "source": "x"}],
                "rag", {}, [])
            body4 = dict(body3)
            body4.update({"qid": "tf-rp-4", "flow": "consult",
                          "messages": [{"role": "user", "content": "孩子英语掉队怎么补"},
                                       {"role": "assistant", "content": "先说说几年级。"},
                                       {"role": "user", "content": "二年级"},
                                       {"role": "assistant", "content": "完整的九板块规划报告，点下方的生成规划报告就能看到。"}]})
            req = urllib.request.Request(BASE + "/api/report",
                                         data=json.dumps(body4, ensure_ascii=False).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            with OP.open(req, timeout=60) as r:
                d = json.loads(r.read().decode("utf-8"))
            rep4 = d.get("report") or {}
            check("问诊版报告也重检索",
                  (rep4.get("evidence") or [{}])[0].get("title") == "重检索真证据"
                  and rep4.get("format") == "consult",
                  "ev=%s" % [e.get("title") for e in rep4.get("evidence") or []])
        finally:
            server.rag_search = rag_orig
        report_mod.llm_complete = llm_complete_orig
    finally:
        srv.shutdown()
        srv.server_close()
        appconfig.CONFIG_PATH = ORIG
        appconfig._LAST_GOOD["cfg"] = None
        try:
            os.remove(CFG)
            os.rmdir(TMP)
        except OSError:
            pass
    print("\n通过 %d 项，失败 %d 项" % (len(OK), len(FAIL)))
    if FAIL:
        print("失败：%s" % "、".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
