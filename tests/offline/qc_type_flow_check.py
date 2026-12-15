#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""题型分流问诊（ADR-0045 + ADR-0049）：DEEP 是否与默认形态两种口径。

ADR-0049 起默认口径 `intent.consult.default_mode=off`：不点 DEEP（flow=auto）一律直答，
问诊只由按钮显式触发（flow=consult），且点了就进——不再按题型拦。
本脚本两段跑：off 段验新口径，auto 段验老口径仍可回退（config 每次 POST 重读）。

用法：python qc_type_flow_check.py（离线、无参数；进程内起服务，端口 8793）
前提：仓库根可导入；.qc_tmp/ 可写；模型用替身（server.detect_intent / llm_stream_iter
打桩），不改写仓库 config.json；桥接未起时检索走 mock 降级，不影响 flow 断言。
断言（M1a off 口径：不点=直答、点了就进）：
  prepare：L5/L2/L1/L4 auto=direct 无码；L5/L1/L4 consult=consult；
           非问诊官 consult=F-01 direct；词根兜底 consult=F-04 direct；
           ask_round>0 不吃来源门（锚定）。
  chat：L5 auto=标准流 prompt；L5/L1 consult=剧本进 prompt。
断言（M1b auto 老口径：问诊官×题型门自动判，ADR-0045）：
  prepare：L5/L2 auto=consult；L1/L3/L4 auto=F-04 direct；L1 consult 仍 F-04 direct。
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

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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


def prep_cfg(default_mode="off"):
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
    con = ic.setdefault("consult", {})
    con["types"] = ["L5", "L2"]
    con["default_mode"] = default_mode
    # 路由固定 rule 口径（ADR-0051）：本脚本验的是 flow/题型分流，用替身判型，
    # 不能让 llm 路由在离线场景真调模型（否则每次跑都要网、还要 1—2 秒/题）。
    (cfg.setdefault("routing", {}))["mode"] = "rule"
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
        # ── M1a：off 口径（ADR-0049）——不点 DEEP 一律直答、点了就进 ──────
        print("\n── off 口径：不点 DEEP=直答，点了就进 ──")
        d = prepare("孩子英语一直掉队，怎么补", stub=stub_intent("L5", MODEL % "L5"))
        check("off auto L5→直答", d.get("flow") == "direct"
              and d.get("intent", {}).get("id") == "L5"
              and "F-04" not in [t.get("code") for t in d.get("trace") or []],
              "flow=%s codes=%s" % (d.get("flow"), [t.get("code") for t in d.get("trace") or []]))

        d = prepare("先补数学还是先补英语", stub=stub_intent("L2", MODEL % "L2"))
        check("off auto L2→直答", d.get("flow") == "direct", "flow=%s" % d.get("flow"))

        d = prepare("孩子英语一直掉队，怎么补", extra={"flow": "consult"},
                    stub=stub_intent("L5", MODEL % "L5"))
        check("off consult L5→问诊", d.get("flow") == "consult"
              and isinstance(d.get("consult"), dict), "flow=%s" % d.get("flow"))

        d = prepare("孩子上课总走神，是不是专注力有问题", extra={"flow": "consult"},
                    stub=stub_intent("L1", MODEL % "L1"))
        check("off consult L1→问诊（题型门放开）", d.get("flow") == "consult",
              "flow=%s" % d.get("flow"))

        d = prepare("北京中考体育多少分", extra={"flow": "consult"},
                    stub=stub_intent("L4", MODEL % "L4"))
        check("off consult L4→问诊（题型门放开）", d.get("flow") == "consult",
              "flow=%s" % d.get("flow"))

        d = prepare("孩子教育金怎么准备", extra={"flow": "consult"},
                    stub=stub_intent("L5", MODEL % "L5"))
        check("off consult 非问诊官→F-01 直答", d.get("flow") == "direct"
              and "F-01" in [t.get("code") for t in d.get("trace") or []],
              "flow=%s codes=%s" % (d.get("flow"), [t.get("code") for t in d.get("trace") or []]))

        d = prepare("孩子英语一直掉队，怎么补", extra={"flow": "consult"},
                    stub=stub_intent("L5", "模型不可用，词根命中「怎么」"))
        check("off consult 词根兜底→F-04 直答", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        d = prepare("孩子英语一直掉队，怎么补",
                    extra={"flow": "consult", "ask_round": 1},
                    stub=stub_intent("L5", "模型不可用，词根命中「怎么」"))
        check("off consult 追问轮不吃来源门", d.get("flow") == "consult", "flow=%s" % d.get("flow"))

        # chat 面：替身模型看剧本进没进 prompt
        fake = FakeLLM()
        ok, sysmsg = chat("孩子英语一直掉队，怎么补", stub_intent("L5", MODEL % "L5"), fake)
        check("chat off L5 auto 标准流 prompt", ok and "时机五律" not in sysmsg and sysmsg,
              "done=%s" % ok)

        fake = FakeLLM()
        ok, sysmsg = chat("孩子英语一直掉队，怎么补", stub_intent("L5", MODEL % "L5"), fake,
                          extra={"flow": "consult", "agent_id": "learning"})
        check("chat off L5 consult 剧本进 prompt", ok and "时机五律" in sysmsg,
              "done=%s 剧本=%s" % (ok, "时机五律" in sysmsg))

        fake = FakeLLM()
        ok, sysmsg = chat("孩子上课总走神，是不是专注力有问题",
                          stub_intent("L1", MODEL % "L1"), fake,
                          extra={"flow": "consult", "agent_id": "learning"})
        check("chat off L1 consult 剧本进 prompt", ok and "时机五律" in sysmsg,
              "done=%s 剧本=%s" % (ok, "时机五律" in sysmsg))

        # ── ADR-0076：首句句式模板与尾章强制二级标题进 prompt ──────────
        print("\n── ADR-0076 首句句式 / 尾章二级标题 ──")
        for tid in ("L1", "L2", "L4"):
            fake = FakeLLM()
            ok, sysmsg = chat("孩子英语一直掉队，怎么补", stub_intent(tid, MODEL % tid), fake)
            check("chat %s 首句句式进 prompt" % tid,
                  ok and "首句句式（ADR-0076" in sysmsg, "done=%s" % ok)
        fake = FakeLLM()
        ok, sysmsg = chat("孩子英语一直掉队，怎么补", stub_intent("L5", MODEL % "L5"), fake)
        check("chat L5 不套首句句式（本批不改）",
              ok and "首句句式（ADR-0076" not in sysmsg, "done=%s" % ok)
        check("chat 尾章强制二级标题规则进 prompt",
              ok and "三个尾章标题必须写成 Markdown 二级标题" in sysmsg)

        # ── M1b：auto 老口径回退（ADR-0045）────────────────────────
        print("\n── auto 老口径：问诊官×题型门自动判（可回退） ──")
        prep_cfg("auto")
        d = prepare("孩子英语一直掉队，怎么补", stub=stub_intent("L5", MODEL % "L5"))
        check("auto L5→问诊", d.get("flow") == "consult"
              and isinstance(d.get("consult"), dict), "flow=%s" % d.get("flow"))

        d = prepare("北京中考体育多少分", stub=stub_intent("L4", MODEL % "L4"))
        codes = [t.get("code") for t in d.get("trace") or []]
        check("auto L4→F-04 直答", d.get("flow") == "direct" and "F-04" in codes,
              "flow=%s codes=%s" % (d.get("flow"), codes))

        d = prepare("孩子上课总走神，是不是专注力有问题", stub=stub_intent("L1", MODEL % "L1"))
        check("auto L1→F-04 直答", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        d = prepare("北京中考体育多少分", extra={"flow": "consult"},
                    stub=stub_intent("L4", MODEL % "L4"))
        check("auto consult L4 仍 F-04 直答", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        d = prepare("孩子英语一直掉队，怎么补", stub=stub_intent("L5", "模型不可用，词根命中「怎么」"))
        check("auto 词根兜底→F-04 直答", d.get("flow") == "direct"
              and "F-04" in [t.get("code") for t in d.get("trace") or []], "flow=%s" % d.get("flow"))

        # 回到 off 口径，供后续报告链断言（报告链与口径无关，保持一致即可）
        prep_cfg("off")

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

        # 直答版重检索降级 → 回退会话证据；问诊版重检索成功 → 换成重检索结果。
        # 两个断言都靠打桩 server.rag_search（server 用 from ... import 持有引用，改
        # layers.rag 无效）。**必须打桩、不能靠桥接真的不在**：本机桥接常驻 7871，
        # 不桩的话「降级回退」断言会因重检索成功而必然失败（环境依赖，非回归）。
        rag_orig = server.rag_search
        try:
            server.rag_search = lambda *a, **k: (
                [{"id": 8, "title": "mock 资料", "content": "mock://降级示例"}], "mock-fallback", {}, [])
            req = urllib.request.Request(BASE + "/api/report",
                                         data=json.dumps(body3, ensure_ascii=False).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            with OP.open(req, timeout=60) as r:
                d = json.loads(r.read().decode("utf-8"))
            rep3 = d.get("report") or {}
            check("桥接降级回退会话证据",
                  (rep3.get("evidence") or [{}])[0].get("title") == "会话证据",
                  "ev=%s" % [e.get("title") for e in rep3.get("evidence") or []])

            # 问诊版报告同口径重检索：假桥接返回真证据（source=rag）→ 报告证据应换成重检索结果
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
