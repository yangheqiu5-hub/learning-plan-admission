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
  6. ADR-0099 阶段三：W-15 三态（联网明确没补上 → W-15+软口径；覆盖/模糊不记）；
     G-19 届别护栏（Q3 高一→2029 届、Q4 高二→2028 届；Q1/Q2/Q6 与无年份负例不触发；
     口径同源：档案高二本轮说高三→2027 届）。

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
STATE = {"pick": {}, "web_calls": [], "last_rag_query": "", "ev": None, "web": None}


def _detect(question, cfg, child=None, agent=None, evidence=None, got_out=None, want_ask=True):
    return copy.deepcopy(TYPES.get("L5")), "模型判定 L5（替身）"


server.detect_intent = _detect

EV = [{"chunk_id": "A1", "title": "选科时间表",
       "content": "选科时间节点一般由学校教务通知，高一下学期期中前后完成预选。"}]


def _fake_rag(q, cfg, rid=None, **kw):
    STATE["last_rag_query"] = str(q or "")
    ev = copy.deepcopy(STATE["ev"] if STATE.get("ev") is not None else EV)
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
    if STATE.get("web") is not None:
        return copy.deepcopy(STATE["web"])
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


def prof(grade):
    p = copy.deepcopy(PROFILE)
    p["children"][0]["grade"] = grade
    return p


EV_COHORT = [{"chunk_id": "A1", "title": "选科时间表",
              "content": "2027届报名时间节点与调整规定以学校通知为准。", "year": "2027"}]
# 只有资料年 2026 + 背景里提了一句「2027届」但无时间事件语境（真实 Q1 误触发形态）：不满足条件③
EV_OLD = [{"chunk_id": "A1", "title": "选科组合数据",
           "content": "2026年选科组合数据仅供参考；北京2027届口径以2027版官方实测为准。"}]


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

        print("\n── 4. ADR-0100 W-15：只认官方层文本覆盖，缺项含官方硬事实时未覆盖必记 ──")
        STATE["ev"] = copy.deepcopy(EV_COHORT)
        STATE["web"] = None
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                         "ans_missing": "官方选科报名时间节点"}
        STATE["web_calls"].clear()
        d = prepare("高一年级什么时候定选科最合适")
        cd = codes_of(d)
        note = str(d.get("answer_note") or "")
        check("Q3 缺项=时间节点 + 联网结果无选科/时间同时覆盖 → W-15",
              "W-15" in cd and "W-14" in cd, str(cd))
        check("W-15 追加必须写进正文的缺口声明（未找到官方材料/以当年官方通知为准）",
              "【缺口声明·必须写进正文】" in note
              and "未找到能直接支撑该缺项的官方材料" in note
              and "具体以当年官方通知为准" in note, note[-160:])
        STATE["web"] = [{
            "title": "北京市教育委员会关于做好高考选科报名工作的通知",
            "url": "https://jw.beijing.gov.cn/a.html",
            "content": "高考选科报名时间安排：报名时间为11月1日至7日。",
            "domain": "jw.beijing.gov.cn", "tier": "official", "official": True,
        }]
        d = prepare("高一年级什么时候定选科最合适")
        note = str(d.get("answer_note") or "")
        check("W-15 负例：联网结果同时覆盖「选科」+「报名/时间安排」→ 不记 W-15、不加口径",
              "W-15" not in codes_of(d) and "已联网补搜但未找到" not in note,
              "codes=%s note=%s" % (codes_of(d), note[-120:]))
        STATE["web"] = [{
            "title": "2027年高考报名时间安排",
            "url": "https://jw.beijing.gov.cn/b.html",
            "content": "报名时间为2026年11月1日至7日。",
            "domain": "jw.beijing.gov.cn", "tier": "official", "official": True,
        }]
        d = prepare("高一年级什么时候定选科最合适")
        note = str(d.get("answer_note") or "")
        check("W-15 模糊态（ADR-0100）：官方句只有时间锚点、不同时含「选科」→ 覆盖不足必记 W-15",
              "W-15" in codes_of(d) and "未找到能直接支撑该缺项的官方材料" in note,
              "codes=%s" % codes_of(d))
        # Q5 体检结论/专业受限同型：同一结果同时含身体条件词+受限词算覆盖；只含主题词=模糊
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                         "ans_missing": "体检结论与专业受限的对应细则"}
        STATE["web"] = [{
            "title": "普通高等学校招生体检工作指导意见",
            "url": "https://www.moe.gov.cn/a.html",
            "content": "患有色弱，有关专业可不予录取；色盲不宜就读部分专业。",
            "domain": "www.moe.gov.cn", "tier": "official", "official": True,
        }]
        d = prepare("高三体检结果对专业选择影响大吗？")
        note = str(d.get("answer_note") or "")
        check("Q5 体检受限：联网结果含色弱/色盲+不予录取/不宜就读 → 覆盖、不记 W-15",
              "W-15" not in codes_of(d) and "已联网补搜但未找到" not in note,
              "codes=%s note=%s" % (codes_of(d), note[-120:]))
        STATE["web"] = [{
            "title": "普通高等学校招生体检工作指导意见",
            "url": "https://www.moe.gov.cn/b.html",
            "content": "高校可结合专业培养要求提出身体条件建议。",
            "domain": "www.moe.gov.cn", "tier": "official", "official": True,
        }]
        d = prepare("高三体检结果对专业选择影响大吗？")
        note = str(d.get("answer_note") or "")
        check("Q5 模糊态（ADR-0100）：只含体检主题/泛词「专业」不覆盖具体受限 → 必记 W-15",
              "W-15" in codes_of(d) and "未找到能直接支撑该缺项的官方材料" in note,
              "codes=%s" % codes_of(d))

        print("\n── 5. ADR-0099 G-19 届别护栏（时间敏感 + 有上届证据）──")
        STATE["ev"] = copy.deepcopy(EV_COHORT)
        STATE["web"] = None
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                         "ans_missing": "官方选科报名时间节点"}
        d = prepare("高一年级什么时候定选科最合适")
        note = str(d.get("answer_note") or "")
        check("Q3 正例：高一 + 时间敏感 + 2027 届证据 → G-19、2029 届、软口径",
              "G-19" in codes_of(d) and "2029 届高一" in note
              and "上届流程参考" in note and "不得说「现在正是窗口期」" in note
              and str((d.get("slots") or {}).get("target_year") or "").startswith("2029"),
              "codes=%s slots=%s note=%s" % (codes_of(d), d.get("slots"), note[-260:]))
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                         "ans_missing": "中途调整选科的具体规定"}
        d = prepare("高二中途还能调整选科吗", {"profile": prof("高二")})
        note = str(d.get("answer_note") or "")
        check("Q4 正例：高二 + 调整选科 + 2027 届证据 → G-19、2028 届、两条路径",
              "G-19" in codes_of(d) and "2028 届高二" in note
              and "上届流程参考" in note and "两条路径" in note
              and "校内走班调整" in note and "高考报名时选报等级考科目" in note
              and str((d.get("slots") or {}).get("target_year") or "").startswith("2028"),
              "codes=%s slots=%s note=%s" % (codes_of(d), d.get("slots"), note[-320:]))

        # 负例：Q1/Q2 非时间敏感，证据只有 2026 资料年、无「20xx届」或月日日期
        STATE["ev"] = copy.deepcopy(EV_OLD)
        for qq, miss in [("中等生必须选物理吗？", "中等生选科策略与成绩适配建议"),
                         ("基础差的学生，选什么组合更容易上本科？", "针对基础差学生的具体组合推荐")]:
            STATE["pick"] = {"mode": "model", "answerable": "partial",
                             "ans_missing": miss}
            d = prepare(qq, {"profile": prof("高一")})
            note = str(d.get("answer_note") or "")
            check("负例：非时间敏感/纯策略题不触发 G-19：%s" % qq[:12],
                  "G-19" not in codes_of(d) and "本轮按 2029 届" not in note,
                  "codes=%s note=%s" % (codes_of(d), note[-160:]))

        # Q6 档案高二、本轮明说高三 → 应按 2027 届高三，不得出现「按 2028 届」
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                         "ans_missing": "冲稳保梯度划分与填报策略"}
        d = prepare("高三志愿填报，“冲稳保”的梯度怎么把握？", {"profile": prof("高二")})
        note = str(d.get("answer_note") or "")
        check("负例 Q6：非时间敏感不触发 G-19，且不得出现「按 2028 届」",
              "G-19" not in codes_of(d) and "按 2028 届" not in note,
              "codes=%s slots=%s" % (codes_of(d), d.get("slots")))

        # 口径同源：档案高二，但本轮家长明说高三 → 按家长说的 2027 届高三，不是 2028 届
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                         "ans_missing": "官方选科报名时间节点"}
        d = prepare("高三什么时候报名选科？", {"profile": prof("高二")})
        note = str(d.get("answer_note") or "")
        slots = d.get("slots") or {}
        check("口径同源：档案高二+本轮说高三 → G-19 按 2027 届高三（非档案 2028 届）",
              "G-19" in codes_of(d) and "按 2027 届高三" in note
              and "按 2028 届" not in note and "高三年级（家长本次说明）" in str(slots.get("grade") or "")
              and str(slots.get("target_year") or "").startswith("2027"),
              "codes=%s slots=%s note=%s" % (codes_of(d), slots, note[-240:]))

        # 条件③精度：非时间敏感题里只是背景提及「2027届」不算；带报名/日期的上届流程才算
        _g_bg = server._cohort_guard(
            "高二", 2026, "中等生必须选物理吗？",
            [{"title": "政策背景", "content": "北京 2027 届口径以 2027 版官方实测为准。", "year": "2021"}])
        check("条件③负例：背景提及 2027 届但无时间语境 → 不触发 G-19",
              _g_bg is None, str(_g_bg))
        _g_dt = server._cohort_guard(
            "高二", 2026, "选科怎么安排",
            [{"title": "选科安排", "content": "2027 届报名时间为 2027 年 3 月 10—12 日。", "year": "2027"}])
        check("条件③正例：明确上届报名日期 + 时间语境 → 触发 G-19（含往届日期/届别）",
              bool(_g_dt) and "含往届日期/届别" in _g_dt["reasons"], str(_g_dt))

        # 无证据年份：即使缺项=时间节点、问题时间敏感，也不触发 G-19
        STATE["ev"] = copy.deepcopy(EV)
        STATE["pick"] = {"mode": "model", "answerable": "partial",
                         "ans_missing": "官方选科报名时间节点"}
        d = prepare("高一年级什么时候定选科最合适")
        note = str(d.get("answer_note") or "")
        check("无证据年份 → 不触发 G-19（不臆造届别护栏）",
              "G-19" not in codes_of(d) and "本轮按 2029 届" not in note,
              "codes=%s" % codes_of(d))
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
