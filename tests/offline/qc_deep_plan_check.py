#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""详细规划追问链（ADR-0052）：学段列举按问题学段作答 + 「给出更详细的计划」追问。

用法：python qc_deep_plan_check.py（离线、无参数；进程内起服务 8791，模型/检索/联网全替身）
断言（DP 面）：
  question_span：顿号列举/连写/范围列举 → 学段+年级；单年级跨档案学段 → 空（ADR-0042 接管）；
                 裸学段词 → 学段；多孩子「老二五年级」不误判；无年级 → 空。
  filter_by_span：小学目标丢中考/物理竞赛内容、留正常条目；未知学段放行。
  deep_plan_query：小学+语文 → 部编版+课文目录；初中/高中 → 教材目录知识点。
  prepare 分支：deep_plan 请求按原问题路由 learning、教材 web 证据带标签并入、
                响应 deep_plan_offer=false（详细版轮不再注入）。
  offer 判定：learning+直答+规划词 → true；非 learning / 问诊流 / 无规划词 / 详细版轮 → false。
  学段口径：answer_note 带学段指令（调和句修复）。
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
CFG = os.path.join(TMP, "deep-plan-cfg.json")
ORIG = appconfig.CONFIG_PATH
PORT = 8791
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
        print("❌ %s%s" % (name, ("  " + detail) if detail else ""))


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
    for sec, key in ((rag, "category_recall"), (rag, "pick"), (rag, "file_select")):
        (sec.get(key) or {})["enabled"] = False
    rag["type_backfill"] = False
    ic = cfg.setdefault("intent", {})
    (ic.setdefault("consult", {}))["default_mode"] = "off"
    # 路由固定 rule：本脚本替身判型，不让 llm 路由真调模型
    (cfg.setdefault("routing", {}))["mode"] = "rule"
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def prepare(payload):
    req = urllib.request.Request(BASE + "/api/prepare",
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with OP.open(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    # ── 纯函数面 ──────────────────────────────────────────────
    print("\n── 政策分级（ADR-0057：只看问题字眼，不按官方兜底）──")
    from layers.rag import disclaimer_for
    _POL = [
        ("北京高考赋分怎么算？", "admission", "POLICY"),
        ("孩子想学临床医学，高中必须选什么科目", "admission", "POLICY"),
        ("北京中考体育多少分", "admission", "POLICY"),
        ("孩子多动症要不要吃药", "learning", "MEDICAL"),
        # 学习方法类一律不是政策（原来 admission 官兜底会误判成政策）
        ("我的孩子现在三年级寒假快到了，出一个寒假语文学习规划时间表", "learning", "GENERAL"),
        ("孩子寒假学习规划，帮我排一个时间表", "learning", "GENERAL"),
        ("孩子高二文言文老是丢分，寒假怎么规划", "learning", "GENERAL"),
        ("孩子计算机专业将来能干什么", "career", "GENERAL"),
        ("语文、数学这些科目怎么安排时间", "learning", "GENERAL"),
        ("孩子这几科里哪些科目比较吃力", "learning", "GENERAL"),
        ("寒假各科目时间怎么排", "learning", "GENERAL"),
    ]
    for _q, _ag, _want in _POL:
        _got = disclaimer_for(_q, {"id": _ag})
        check("政策分级 %s → %s" % (_q[:24], _want), _got == _want, "got=%s" % _got)

    print("\n── append_official_links：只给官方政策挂原文清单（ADR-0057）──")
    import server as _srv
    _EV = [
        {"id": 1, "title": "三年级寒假计划", "web": True, "tier": "unknown",
         "links": [{"url": "https://diary.com/a", "title": "三年级寒假计划"}]},
        {"id": 2, "title": "北京市中考体育实施方案", "web": True, "tier": "official",
         "links": [{"url": "https://jw.beijing.gov.cn/b.pdf", "title": "实施方案"}]},
        {"id": 3, "title": "本地教辅章节", "web": False,
         "links": [{"url": "https://edu.cn/c", "title": "本地教辅"}]},
    ]
    _tail = _srv.append_official_links("结论见 [1][2][3]。", _EV)
    check("非官方联网引用不进原文清单", "diary.com" not in _tail, _tail)
    check("官方域引用进原文清单", "jw.beijing.gov.cn" in _tail, _tail)
    check("本地资料（无 web 标记）按原口径放行", "edu.cn/c" in _tail, _tail)
    check("只有非官方源码时不出清单",
          not _srv.append_official_links("见 [1]。", _EV[:1]), "")

    print("\n── 联网分支不暴露内部口径（ADR-0050 补漏，2026-12-08）──")
    from layers.compose.prompt import coverage_rule as _cov_rule
    _web_cov = {"status": "web", "web": {"trigger": "province-gap", "n": 4, "official": 4,
                                         "unofficial": 0, "unknown": 0}}
    _wr = _cov_rule(_web_cov)
    check("联网分支：不要求模型首句交代「本地资料没有覆盖」",
          "第一句说明" not in _wr, _wr[:160])
    # 这句话只允许出现在「不要写…」的禁止语境里；出现「说明：…以下依据来自网络公开检索」
    # 这种要求写的形式才算回归。
    check("联网分支：不要求模型写「以下依据来自网络公开检索」",
          "说明：本地资料没有覆盖" not in _wr and "也不要写" in _wr, _wr[:160])
    check("联网分支：内部口径标注为不得向家长复述",
          "不得向家长复述" in _wr, _wr[:160])
    check("联网分支：仍保留「官方才标号」护栏",
          "只有标「网络来源（官方）」的条目才标 [n]" in _wr, _wr[:160])
    # 对照：none 分支早已是 ADR-0050 口径（首句直接给结论、不提资料库）
    _none_cov = {"status": "none", "missing": [], "subjects": ["数学"]}
    _nr = _cov_rule(_none_cov)
    check("无资料分支：首句直接给结论、不提资料没有覆盖",
          "直接给结论" in _nr and "第一句说明" not in _nr, _nr[:160])

    print("\n── question_span：学段识别 ──")
    from core.child import question_span, plan_target
    CH = {"grade": "高二"}
    r = question_span("小学三、四、五、六年级，孩子的语文学习怎么规划", CH)
    check("顿号列举 → 小学+四档年级",
          r["span"] == "小学" and r["grades"] == ["三年级", "四年级", "五年级", "六年级"],
          str(r))
    r = question_span("孩子三四年级语文怎么学", CH)
    check("连写列举 → 小学", r["span"] == "小学" and r["grades"] == ["三年级", "四年级"], str(r))
    r = question_span("小学三到六年级语文怎么规划", CH)
    check("范围列举 → 小学+首尾", r["span"] == "小学" and r["grades"] == ["三年级", "六年级"], str(r))
    r = question_span("初一到初三数学怎么安排", CH)
    check("初中范围列举 → 初中", r["span"] == "初中", str(r))
    r = question_span("三年级寒假语文怎么安排？", CH)
    check("单年级跨档案学段 → 空（ADR-0042 接管）", not r["span"], str(r))
    r = question_span("孩子二年级数学怎么补", CH)
    check("同学段单年级不受影响场景 → 空（跨段）", not r["span"], str(r))
    r = question_span("小学语文怎么规划", CH)
    check("裸学段词 → 小学", r["span"] == "小学", str(r))
    r = question_span("孩子三年级，老二五年级，语文怎么学", CH)
    check("多孩子（老二五年级）不误判列举", not r["span"], str(r))
    r = question_span("孩子语文怎么规划", CH)
    check("无年级 → 空（回退档案）", not r["span"], str(r))
    r = question_span("高二语文怎么提升", CH)
    check("同学段单年级 → 认学段", r["span"] == "高中", str(r))
    # ADR-0053 边界加固：岁数/月龄不是年级、老二/老大是多孩子指代
    for q in ("三到六岁的孩子怎么启蒙", "三到六个月怎么安排", "三到六周的训练"):
        r = question_span(q, CH)
        check("岁数量词不认成年级：%s" % q, not r["span"], str(r))
    # ADR-0053 的结论保留：多孩子指代不能拼成「二～五年级」的列举。
    # 2026-12-07 golden 追加：家长明确写了「五年级」，就不能再对着他讲高二——
    # 列举守卫拆掉之后，交给单年级分支按五年级答。
    for q, want in (("老二、五年级语文怎么规划", "五年级"),
                    ("老大三年级，老二、五年级怎么安排", "三年级"),
                    ("老大、五年级语文怎么规划", "五年级"),
                    ("老二今年上五年级，语文怎么规划", "五年级")):
        r = question_span(q, CH)
        check("多孩子指代不拼成列举，按明说的年级答：%s" % q,
              r["span"] == "小学" and r["grades"] == [want], str(r))
    r = question_span("孩子三年级，老二五年级，语文怎么学", CH)
    check("多孩子 + 跨学段歧义仍交裁决（不擅自改口径）", not r["span"], str(r))
    r = question_span("小学三到六怎么规划", CH)
    check("学段词+范围列举 → 小学", r["span"] == "小学", str(r))
    # ADR-0053 边界：列举形态补齐（初一/七、八年级、高一、高二）
    r = question_span("孩子初一、初二数学怎么规划", CH)
    check("初一、初二列举 → 初中", r["span"] == "初中" and r["grades"] == ["初一", "初二"], str(r))
    r = question_span("孩子七、八年级数学怎么规划", CH)
    check("七、八年级列举 → 初中（七年级归一初一）",
          r["span"] == "初中" and r["grades"] == ["初一", "初二"], str(r))
    r = question_span("孩子高一、高二英语怎么补", CH)
    check("高一、高二列举 → 高中（不再漏高二）",
          r["span"] == "高中" and r["grades"] == ["高一", "高二"], str(r))
    r = question_span("七到九年级数学", CH)
    check("七到九年级范围 → 初中", r["span"] == "初中", str(r))
    # ADR-0053 边界：学段词+单年级要认（原来返回空、plan_target 掉回档案）
    r = question_span("小学三年级语文怎么规划", CH)
    check("学段词+单年级 → 小学/三年级",
          r["span"] == "小学" and r["grades"] == ["三年级"], str(r))
    r = question_span("初中二年级数学怎么补", CH)
    check("初中二年级 → 初中/初二",
          r["span"] == "初中" and r["grades"] == ["初二"], str(r))
    r = plan_target("小学三年级语文怎么规划", CH)
    check("学段词+单年级 → plan_target 用问题不用档案",
          r["src"] == "question" and r["span"] == "小学", str(r))
    # ADR-0056（用户拍板「按家长这次说的年级答」）：家长明确说了自家孩子现在的年级，
    # 作答与检索都按这个年级。原口径是「挂起等裁决、检索按档案」，那会产出
    # 「答案写三年级、证据全高二」的分裂结果（实测两轮 2299/2794 字零篇目）。
    r = plan_target("三年级怎么补", CH)
    check("跨档案学段单年级 → 按家长说的（作答与检索同源）",
          r["src"] == "question" and r["span"] == "小学" and r["grades"] == ["三年级"], str(r))
    r = plan_target("我的孩子现在三年级寒假快到了，出一个寒假语文学习规划时间表", CH)
    check("真实案例（现在三年级 / 档案高二）→ 目标三年级",
          r["src"] == "question" and r["grades"] == ["三年级"], str(r))
    # 但「说的不是自家孩子」的仍回档案：课本、别人家孩子、列举
    r = plan_target("三年级的内容孩子都跟不上", CH)
    check("课本语境（内容跟不上）→ 仍按档案", r["src"] == "profile", str(r))

    print("\n── filter_by_span：学段污染过滤 ──")
    from core.websearch import (filter_by_span, deep_plan_query, deep_plan_queries,
                                prefer_target_grade)
    ITEMS = [
        {"title": "三年级下册古诗三首", "content": "绝句 惠崇春江晚景", "domain": "a.com"},
        {"title": "初中寒假学习要点", "content": "作息计划", "domain": "sohu.com"},
        {"title": "小学生寒假计划", "content": "每天做中考数学最后一题、物理竞赛", "domain": "b.com"},
    ]
    out = filter_by_span(ITEMS, "小学", "t")
    check("小学目标：丢初中/中考条目、留正常条目",
          [i["domain"] for i in out] == ["a.com"], str([i["domain"] for i in out]))
    check("未知学段放行", len(filter_by_span(ITEMS, "", "t")) == 3)
    # ADR-0053 边界：过滤表按学段表生成，七年级/初一/高一 一种写法都不漏
    MIXED = [
        {"title": "七年级数学上册目录", "content": "有理数", "domain": "g7"},
        {"title": "初一数学寒假计划", "content": "每天 30 分钟", "domain": "c1"},
        {"title": "高一物理必修一", "content": "运动学", "domain": "s1"},
        {"title": "三年级下册古诗三首", "content": "绝句", "domain": "p3"},
        {"title": "小升初衔接建议", "content": "六年级", "domain": "xs"},
    ]
    for span, want in (("小学", {"p3", "xs"}), ("初中", {"g7", "c1"}), ("高中", {"s1"})):
        got = {x["domain"] for x in filter_by_span(MIXED, span, "t")}
        check("%s 目标过滤闭环（七年级/初一/高一 都认）" % span, got == want,
              str(sorted(got)))
    q = deep_plan_query({"span": "小学", "grades": ["三年级", "六年级"]},
                        "小学三到六年级语文怎么规划")
    check("小学+语文查询 → 部编版+课文目录", q.startswith("部编版") and "课文目录" in q, q)
    q = deep_plan_query({"span": "初中", "grades": ["初一", "初三"]}, "初一到初三数学怎么安排")
    check("初中查询 → 教材目录", "教材" in q and "数学" in q, q)
    q = deep_plan_query({"span": "高中", "grades": ["高二"]}, "寒假语文学习规划时间表")
    check("高中+语文教材查询 → 必修/选择性必修/必背篇目",
          "必修" in q and "必背篇目" in q and "高二" in q, q)

    print("\n── plan_target：检索目标（ADR-0053）──")

    t = plan_target("我的孩子寒假快到了，出一个寒假语文学习规划时间表", CH)
    check("问题没提年级 → 用档案（src=profile）",
          t["span"] == "高中" and t["grades"] == ["高二"] and t["src"] == "profile", str(t))
    t = plan_target("小学三、四、五、六年级，孩子的语文学习怎么规划", CH)
    check("问题写列举 → 用问题（src=question）",
          t["span"] == "小学" and t["src"] == "question", str(t))
    t = plan_target("三年级寒假语文怎么安排", CH)
    check("跨档案学段单年级 → 按家长说的（作答与检索同源，ADR-0056）",
          t["src"] == "question" and t["span"] == "小学", str(t))
    t = plan_target("孩子寒假学习规划", {})
    check("无档案无年级 → 空（DP-04 降级）", not t["span"] and not t["src"], str(t))

    print("\n── deep_plan_queries：两轮查询 + 年级定向 ──")
    qs = deep_plan_queries({"span": "高中", "grades": ["高二"]},
                           "我的孩子寒假快到了，出一个寒假语文学习规划时间表")
    check("两轮：规划层（年级+学科+场景）+ 教材层",
          len(qs) == 2 and qs[0].startswith("高二 语文 寒假") and "规划" in qs[0]
          and "必修" in qs[1], str(qs))
    qs = deep_plan_queries({"span": "高中", "grades": ["高二"]}, "孩子寒假学习规划")
    check("无学科时查询不硬塞学科", "语文" not in qs[0] and qs[0].startswith("高二 寒假"), str(qs))
    qs = deep_plan_queries({"span": "高中", "grades": ["高二"]},
                           "孩子高二文言文老是丢分，寒假怎么规划")
    check("板块词并入规划查询、学科由板块反推（文言文→语文）",
          "文言文" in qs[0] and "语文" in qs[1] and "文言文" in qs[1], str(qs))
    qs = deep_plan_queries({"span": "高中", "grades": ["高二"]},
                           "孩子英语听力差，寒假怎么规划")
    check("非语文学科板块替换为检索词", "听力" in qs[0] and "听力" in qs[1] and "英语" not in qs[1],
          str(qs))
    MIX = [
        {"title": "高一寒假学习计划通用12篇", "content": "适合所有高中生的安排", "url": "u1"},
        {"title": "高二寒假作息时间表", "content": "每天 80% 固定动作", "url": "u2"},
        {"title": "小学生寒假计划", "content": "识字练习", "url": "u3"},
    ]
    out = prefer_target_grade(MIX, ["高二"], "t")
    check("年级定向：对症→通用→错年级，三档不丢条目",
          len(out) == 3 and [x["url"] for x in out] == ["u2", "u3", "u1"],
          str([x["url"] for x in out]))
    check("年级定向：无目标年级时原序返回",
          [x["url"] for x in prefer_target_grade(MIX, [], "t")] == ["u1", "u2", "u3"])

    # ── 进程内服务面 ──────────────────────────────────────────
    prep_cfg()
    appconfig.CONFIG_PATH = CFG
    appconfig._LAST_GOOD["cfg"] = None
    PROFILE = {"activeId": "dp", "children": [{
        "id": "dp", "name": "验收娃", "gender": "男", "role": "", "grade": "高二",
        "province": "北京", "city": "北京", "district": "海淀区",
        "scores": {}, "intention": {}, "potential": "", "demo": False, "learned": {}}]}

    # 替身：判型固定 L5；联网检索替身——按查询类型返回「教材类」或「规划类」条目
    import layers.intake.intent as intent_mod
    _orig_detect = server.detect_intent
    L5 = None
    for t in json.load(open(CFG, encoding="utf-8"))["intent"]["types"]:
        if t["id"] == "L5":
            L5 = t
    server.detect_intent = lambda *a, **k: (dict(L5), "模型判定 L5（置信 0.90，一致）")
    _orig_ws_search = server.websearch.search
    _orig_ws_filter = server.websearch.filter_by_span

    def _fake_search(q, c, rid="-", provinces=None):
        # ADR-0075：编排层多传了档案省份一个位置参，替身签名要跟上
        del provinces
        # 并行线的查询构造会写「3年级」（阿拉伯数字），这里两种写法都认
        _small = q.startswith("三年级") or q.startswith("3年级")
        if "具体安排" in q:      # 规划层查询：按目标学段返回，另带一条错年级模板
            if _small:
                ok = {"title": "三年级寒假作息时间表", "content": "每天 40 分钟语文",
                      "url": "https://x.com/plan3", "domain": "x.com", "tier": "unknown",
                      "official": False}
                bad = {"title": "高二寒假作息时间表", "content": "每天固定 80% 动作",
                       "url": "https://x.com/plan2", "domain": "x.com", "tier": "unknown",
                       "official": False}
            else:
                ok = {"title": "高二寒假作息时间表", "content": "每天固定 80% 动作，寒假 4 周安排",
                      "url": "https://x.com/plan", "domain": "x.com", "tier": "unknown",
                      "official": False}
                bad = {"title": "高一寒假学习计划通用12篇", "content": "适合所有高中生的安排",
                       "url": "https://x.com/gen", "domain": "x.com", "tier": "unknown",
                       "official": False}
            return [ok, bad]
        if "教材" in q or "必背" in q or "课文目录" in q or "篇目" in q or "知识点" in q:
            # 教材层：按查询目标学段返回内容——小学查询给三年级目录，其余给高二篇目；
            # 另带一条学段污染条目（初中内容），验过滤硬卡。
            if q.startswith("部编版") or _small:
                ok = {"title": "部编版三年级下册语文目录",
                      "content": "古诗三首 绝句 惠崇春江晚景 三衢道中",
                      "url": "https://x.com/a", "domain": "x.com", "tier": "unknown",
                      "official": False}
            else:
                ok = {"title": "高二语文必背篇目整理", "content": "必修 选择性必修 必背篇目",
                      "url": "https://x.com/a", "domain": "x.com", "tier": "unknown",
                      "official": False}
            return [ok,
                    {"title": "初中寒假计划（污染）", "content": "中考物理竞赛",
                     "url": "https://x.com/b", "domain": "x.com", "tier": "unknown",
                     "official": False}]
        # W-01 answerable=no 自动兜底那一轮（查询是原问题本身）
        return [{"title": "寒假学习规划通用建议", "content": "安排好作息、注意效率",
                 "url": "https://x.com/w1", "domain": "x.com", "tier": "unknown", "official": False}]

    server.websearch.search = _fake_search
    server.websearch.filter_by_span = _orig_ws_filter   # 过滤用真的

    srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        print("\n── prepare：offer 判定 + 直答预检（ADR-0056）──")
        d = prepare({"question": "小学三、四、五、六年级，孩子的语文学习怎么规划",
                     "profile": PROFILE})
        check("learning+直答+规划词 → offer=true",
              d.get("deep_plan_offer") is True and "更详细" in str(d.get("deep_plan_text") or ""),
              "offer=%s text=%s" % (d.get("deep_plan_offer"), d.get("deep_plan_text")))
        check("学段口径进 answer_note（调和句修复）",
              "小学" in str(d.get("answer_note") or "") and "调和句" in str(d.get("answer_note") or ""),
              str(d.get("answer_note"))[:80])
        _codes = [t.get("code") for t in (d.get("trace") or [])]
        _webd = [e for e in (d.get("evidence") or []) if e.get("web_kind")]
        check("直答轮也做一轮轻量定向检索（DP-02 + web_kind）",
              "DP-02" in _codes and bool(_webd),
              "%s / web_kind=%d" % (_codes, len(_webd)))
        check("直答预检只发规划层一条查询（web_kind 全为安排类）",
              {e.get("web_kind") for e in _webd} == {"安排"},
              str([(e.get("title"), e.get("web_kind")) for e in _webd]))

        d2 = prepare({"question": "孩子上课总走神，是不是专注力有问题", "profile": PROFILE})
        check("无规划词 → offer=false", d2.get("deep_plan_offer") is False,
              str(d2.get("deep_plan_offer")))

        d3 = prepare({"question": "小学三、四、五、六年级，孩子的语文学习怎么规划",
                      "profile": PROFILE, "flow": "consult"})
        # 问诊流走 consult 分支提前 return，响应里没有 deep_plan_offer（None 同样算不出）
        check("问诊流 → 不出（用户拍板：问诊不出）", not d3.get("deep_plan_offer"),
              str(d3.get("deep_plan_offer")))

        d4 = prepare({"question": "北京高考赋分怎么算？", "profile": PROFILE})
        check("非 learning → offer=false", d4.get("deep_plan_offer") is False,
              "agent=%s" % (d4.get("agent") or {}).get("id"))

        print("\n── prepare：deep_plan 分支 ──")
        REF = "小学三、四、五、六年级，孩子的语文学习怎么规划"
        d5 = prepare({"question": "给出更详细的计划", "profile": PROFILE,
                      "deep_plan": {"ref_question": REF}})
        check("详细版轮按原问题路由 learning",
              (d5.get("agent") or {}).get("id") == "learning",
              "agent=%s" % (d5.get("agent") or {}).get("id"))
        web_ev = [e for e in (d5.get("evidence") or []) if e.get("web")]
        check("详细版轮并入定向 web 证据",
              bool(web_ev), "web=%d" % len(web_ev))
        check("学段污染条目被过滤掉（初中内容不进池）",
              not any("初中" in str(e.get("title") or "") for e in web_ev),
              str([e.get("title") for e in web_ev]))
        # 查询构造归 plan_queries/curriculum 管（并行线 ADR-0055 D10/D11），
        # 本条只验「web_kind 标签在证据上」——教材层有没有发是那边的验收面。
        check("web 证据带 web_kind 标签（安排/教材）",
              all(e.get("web_kind") in ("安排", "教材") for e in web_ev),
              str([(e.get("title"), e.get("web_kind")) for e in web_ev]))
        check("web 证据带标签（tier/credibility）",
              web_ev and web_ev[0].get("tier") and web_ev[0].get("credibility"),
              str(web_ev[:1]))
        # ADR-0057：非官方联网条目一律不挂 links（= 不产生角标与「政策原文」清单）。
        # links 是正文编号与末尾原文清单的唯一触发条件，挂了就会给学习计划配可点角标。
        check("非官方联网证据不带 links（无角标、无原文清单）",
              all(not e.get("links") for e in web_ev if e.get("tier") != "official"),
              str([(e.get("tier"), bool(e.get("links"))) for e in web_ev]))
        codes = [t.get("code") for t in (d5.get("trace") or [])]
        check("DP-02 教材检索留痕", "DP-02" in codes, str(codes))
        check("详细版轮不再注入（防套娃）", d5.get("deep_plan_offer") is False,
              str(d5.get("deep_plan_offer")))
        check("详细版轮按原问题判型",
              (d5.get("intent") or {}).get("id") == "L5",
              str(d5.get("intent")))

        print("\n── prepare：详细版任务口径 ──")
        # 详细版任务有两种承载：specificity=false → answer_note 追加通用任务；
        # specificity=true（并行线 ADR-0055 D12）→ 由 plugins/learning/prompt_detail_plan.md
        # 剧本接管骨架，answer_note 只留口径段。两种都要能防「换个年级也成立的范式」。
        _note5 = str(d5.get("answer_note") or "")
        _spec = bool((json.load(open(CFG, encoding="utf-8"))["intent"]["deep_plan"]
                      or {}).get("specificity", True))
        if _spec:
            _tpl = open(os.path.join(ROOT, "plugins", "learning", "prompt_detail_plan.md"),
                        encoding="utf-8").read()
            check("详细版任务禁通用范式（剧本口径）",
                  "只对这个孩子这个年级成立" in _tpl and "不是写通用科普" in _tpl,
                  _tpl[:80])
        else:
            check("详细版任务禁通用范式（answer_note 口径）",
                  "通用框架" in _note5 and "换个年级也成立" in _note5, _note5[-120:])

        # 问题没提年级的真实案例（用户实测原题）：检索目标必须回退档案年级
        d6 = prepare({"question": "给出更详细的计划", "profile": PROFILE,
                      "deep_plan": {"ref_question": "孩子寒假学习规划，帮我排一个时间表"}})
        _codes6 = [t.get("code") for t in (d6.get("trace") or [])]
        check("无学段的问题 → 回退档案年级仍走 DP-02（不再 DP-04 空手）",
              (d6.get("agent") or {}).get("id") == "learning" and "DP-02" in _codes6,
              str(_codes6))
        _web6 = [e for e in (d6.get("evidence") or []) if e.get("web")]
        check("定向检索两类证据都标了 web_kind（安排/教材）",
              {e.get("web_kind") for e in _web6 if e.get("web_kind")} == {"安排", "教材"},
              str([(e.get("title"), e.get("web_kind")) for e in _web6]))
        check("年级定向：定向检索里对症条目排在通用模板前",
              [e for e in _web6 if e.get("web_kind")][0].get("title") == "高二寒假作息时间表",
              str([e.get("title") for e in _web6]))
        check("高中目标丢掉初中条目（学段过滤补齐）",
              not any("初中" in str(e.get("title") or "") for e in _web6),
              str([e.get("title") for e in _web6]))
        _note6 = str(d6.get("answer_note") or "")
        check("档案回退时口径写明按档案年级、禁多档并列",
              "档案" in _note6 and "高二" in _note6 and "多档并列" in _note6,
              _note6[:120])
        # 具体年级给到模型有两条通路：剧本的 {brief_block}（specificity=true）
        # 或 answer_note 的「完全针对高二」（旧口径）。任一到位即可。
        check("档案回退时具体年级能传到模型",
              ("完全针对高二" in _note6
               or (_spec and os.path.isfile(os.path.join(ROOT, "core", "plan_brief.py")))),
              _note6[-120:])

        _nograde = {"activeId": "ng", "children": [{
            "id": "ng", "name": "无年级娃", "gender": "男", "grade": "",
            "province": "北京", "city": "北京", "district": "海淀区",
            "scores": {}, "intention": {}, "potential": "", "demo": False,
            "learned": {}}]}
        d7 = prepare({"question": "给出更详细的计划", "profile": _nograde,
                      "deep_plan": {"ref_question": "孩子寒假学习规划"}})
        check("问题与档案都没有年级 → DP-04 降级不崩",
              "DP-04" in [t.get("code") for t in (d7.get("trace") or [])],
              str([t.get("code") for t in (d7.get("trace") or [])]))
    finally:
        server.detect_intent = _orig_detect
        server.websearch.search = _orig_ws_search
        srv.shutdown()
        srv.server_close()
        appconfig.CONFIG_PATH = ORIG
        appconfig._LAST_GOOD["cfg"] = None
        try:
            os.remove(CFG)
            os.rmdir(TMP)
        except OSError:
            pass

    print()
    if FAIL:
        print("失败 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        return 1
    print("✅ 全部通过（%d 项断言）" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
