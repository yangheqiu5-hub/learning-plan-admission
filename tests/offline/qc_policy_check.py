#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""升学政策入口 离线验收（2026-12-18，ADR-0093）。

用法：python qc_policy_check.py（离线、无参数；不起服务、不调模型、不联网）
覆盖：
  1. policy manifest 字段与人设（id/display_name/persona/priority/keywords/slots）
  2. 区槽位 19 项（16 区含海淀 + 燕山 + 经开 + 全市）；户籍「非京籍」排在「京籍」前
  3. kb_scope 归属：policy 挂升学政策语料、admission 已摘除（单一事实源）
  4. _ROUTE_BOUNDARY 含 policy 与学段判据；admission 不再覆盖幼小初入学政策
  5. rule 口径词表分派：升学政策题→policy、选科题→admission、学段 tie-break、学科学习让路
  6. _filter_evidence_by_district：他区剔除/本区保留/市级保留/横向对照保留/全市不过滤/
     非 policy 不生效/三来源优先级（问题>会话>档案）
  7. 省名兜底（2026-12-18 新缺口）：policy 入口零省名时挂链按北京过滤，他省官方域不挂
  8. 日志回归修复（P1/P3/P4/P5）
  8b. 评审修复回归（Q01–Q35 评审）：缺口A 全市哨兵穿透态、缺口K 社保/断缴/补救、
      Q12/Q13 学段词抢占学习题、P0-2 拆分链路三断点、P2 官方域/主题词/承接词、
      Q03/Q06 缺槽不生成追问表单、上海区级官方域
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

TMP = os.path.join(ROOT, ".qc_tmp")
CFG = os.path.join(TMP, "policy-cfg.json")
FAIL, OK = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print("✅ %s" % name)
    else:
        FAIL.append(name)
        print("❌ %s %s" % (name, detail))


def prep_cfg():
    """复制真实 config 到 .qc_tmp（绝不改仓库 config），只压掉会触网的开关。"""
    os.makedirs(TMP, exist_ok=True)
    cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    (cfg.setdefault("routing", {}))["mode"] = "rule"
    (cfg.get("web_search") or {})["enabled"] = False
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
from layers import dispatch  # noqa: E402

EXPS = {a["id"]: a for a in load_experts(cfg=CFG_DATA)}
GENERAL = EXPS.get("general")


def main():
    # ── 1. manifest 字段与人设 ─────────────────────────────────
    print("\n── 1. policy manifest ──")
    pol = EXPS.get("policy") or {}
    check("policy 插件已启用", bool(pol), "load_experts 无 policy")
    check("id/display_name/内部名",
          pol.get("id") == "policy" and pol.get("display_name") == "升学政策"
          and pol.get("name") == "升学政策官", str(pol.get("name")))
    check("persona 含「只依据官方文件」「不确定就明说」",
          "官方文件" in (pol.get("persona") or "") and "不确定" in (pol.get("persona") or ""),
          str(pol.get("persona")))
    check("priority=15（learning10 < policy15 < admission20）",
          pol.get("priority") == 15 and (EXPS.get("admission") or {}).get("priority") == 20
          and (EXPS.get("learning") or {}).get("priority") == 10,
          str(pol.get("priority")))
    kws = pol.get("keywords") or []
    check("关键词接管升学政策词（幼升小/小升初/中考/非京籍/京籍/材料）",
          all(w in kws for w in ("幼升小", "小升初", "中考", "非京籍", "京籍", "材料")),
          str([w for w in ("幼升小", "小升初", "中考", "非京籍", "京籍", "材料") if w not in kws]))
    adm_kws = (EXPS.get("admission") or {}).get("keywords") or []
    check("admission 不再持有升学政策词（幼升小/派位/学区划片/非京籍）",
          not any(w in adm_kws for w in ("幼升小", "小升初", "派位", "学区", "非京籍")),
          str([w for w in ("幼升小", "小升初", "派位", "学区", "非京籍") if w in adm_kws]))
    check("admission 内部名已改「高中选科官」（name 不再撞车）",
          (EXPS.get("admission") or {}).get("name") == "高中选科官",
          str((EXPS.get("admission") or {}).get("name")))

    # ── 2. 槽位 ───────────────────────────────────────────────
    print("\n── 2. 槽位 ──")
    slots = {s["key"]: s for s in (pol.get("slots") or [])}
    check("三个槽位：district/stage/hukou",
          set(slots) == {"district", "stage", "hukou"}, str(sorted(slots)))
    d_opts = (slots.get("district") or {}).get("options") or []
    check("区槽位 19 项（16 区含海淀 + 燕山 + 经开 + 全市）",
          len(d_opts) == 19 and "海淀" in d_opts and "燕山" in d_opts
          and "经开" in d_opts and "全市" in d_opts, str(len(d_opts)))
    check("区槽位覆盖北京 16 区",
          all(w in d_opts for w in ("东城", "西城", "朝阳", "丰台", "石景山", "海淀",
                                    "门头沟", "房山", "通州", "顺义", "昌平", "大兴",
                                    "怀柔", "平谷", "密云", "延庆")), str(d_opts))
    check("学段槽位 3 项", (slots.get("stage") or {}).get("options") == ["幼升小", "小升初", "中考"],
          str((slots.get("stage") or {}).get("options")))
    h_opts = (slots.get("hukou") or {}).get("options") or []
    check("户籍「非京籍」排在「京籍」前（选项表顺序取首个命中）",
          h_opts and h_opts[0] == "非京籍" and "京籍" in h_opts, str(h_opts))

    # ── 3. kb_scope 归属 ──────────────────────────────────────
    print("\n── 3. kb_scope ──")
    scope = json.load(open(os.path.join(ROOT, "data", "kb_scope.json"), encoding="utf-8"))
    agents = scope.get("agents") or {}
    check("policy 挂升学政策语料", agents.get("policy") == ["升学政策/*.md"], str(agents.get("policy")))
    check("admission 已摘除升学政策 glob",
          "升学政策/*.md" not in (agents.get("admission") or []), str(agents.get("admission")))
    check("kb_scope version 已升到 9 且 updated 2026-12-18",
          scope.get("version") == 9 and scope.get("updated") == "2026-12-18",
          "%s / %s" % (scope.get("version"), scope.get("updated")))

    # ── 4. 路由边界 ──────────────────────────────────────────
    print("\n── 4. 路由边界 ──")
    rb = dispatch._ROUTE_BOUNDARY
    check("边界含 policy 与幼升小/小升初/中考判据",
          "policy" in rb and "幼升小" in rb and "小升初" in rb and "中考" in rb)
    check("边界含学段优先判据", "学段" in rb)

    # ── 5. rule 口径词表分派 ─────────────────────────────────
    print("\n── 5. rule 词表分派 ──")

    def route(q):
        a, _how, _why = dispatch._route_by_rule(q, CFG_DATA, list(EXPS.values()), GENERAL)
        return (a or {}).get("id")

    check("「东城区幼升小怎么报名」→ policy", route("东城区幼升小怎么报名") == "policy")
    check("「非京籍在海淀区小升初需要什么条件」→ policy",
          route("非京籍在海淀区小升初需要什么条件") == "policy")
    check("「选科物理和化学要不要一起选」→ admission",
          route("选科物理和化学要不要一起选") == "admission")
    check("学段 tie-break：中考报名 → policy",
          route("中考报名需要什么材料") == "policy")
    check("学段 tie-break：高考报名 → admission",
          route("高考报名什么时候开始") == "admission")
    check("学科学习让路：「高二语文从现在到高考怎么安排」→ learning",
          route("高二语文从现在到高考怎么安排") == "learning")

    # ── 6. 区级证据过滤 ───────────────────────────────────────
    print("\n── 6. 区级证据过滤（E-15）──")
    # 双源无漂移（F1，2026-12-18 评审）：websearch.BEIJING_DISTRICTS 与
    # server._DISTRICT_ALIASES 是两份 18 区名表（避免循环依赖的刻意双源），
    # 断言两表简称集合完全相等——将来加区/改简称只改一处会在这里挂。
    from core import websearch as _ws
    pairs = {short for short, _full in server._DISTRICT_ALIASES}
    check("区名双源一致（BEIJING_DISTRICTS == _DISTRICT_ALIASES 首元素集合）",
          set(_ws.BEIJING_DISTRICTS) == pairs,
          "websearch-only=%s server-only=%s" % (
              sorted(set(_ws.BEIJING_DISTRICTS) - pairs),
              sorted(pairs - set(_ws.BEIJING_DISTRICTS))))
    EV = [
        {"id": 1, "title": "西城区2026年义务教育入学工作实施意见", "file_name": "西城.md"},
        {"id": 2, "title": "一、总时间轴", "file_name": "05-延迟入学（2026）.md"},   # rel=东城
        {"id": 3, "title": "北京市教育委员会关于入学工作的意见", "file_name": "市教委.md"},
        {"id": 4, "title": "00-16区幼升小横向对照（2026年）",
         "file_name": "00-16区幼升小横向对照（2026年）.md"},
        {"id": 5, "title": "海淀区2026年义务教育阶段入学实施意见", "file_name": "海淀.md"},
    ]
    kept, n = server._filter_evidence_by_district(
        EV, "东城区幼升小怎么报名", "", None, "policy")
    ids = [e["id"] for e in kept]
    check("问东城：西城/海淀被剔除、东城专项（rel 兜底）保留",
          n == 2 and ids == [2, 3, 4], "剔除=%d 保留=%s" % (n, ids))
    check("市级文件保留", 3 in ids)
    check("横向对照保留", 4 in ids)
    kept, n = server._filter_evidence_by_district(EV, "北京全市幼升小政策", "", None, "policy")
    check("「全市」不过滤（哨兵）", n == 0 and len(kept) == 5, "n=%d" % n)
    kept, n = server._filter_evidence_by_district(EV, "东城区幼升小怎么报名", "", None, "admission")
    check("非 policy 入口不生效（安全侧）", n == 0 and len(kept) == 5, "n=%d" % n)
    kept, n = server._filter_evidence_by_district(EV, "", "西城", {"district": "东城"}, "policy")
    ids = [e["id"] for e in kept]
    check("三来源优先级：会话回传（西城）盖过档案（东城）",
          ids == [1, 3, 4], "保留=%s" % ids)
    kept, n = server._filter_evidence_by_district(EV, "那西城呢", "", {"district": "东城"}, "policy")
    check("追问换区：本轮问题（西城）盖过档案（东城）",
          [e["id"] for e in kept] == [1, 3, 4],
          "保留=%s" % [e["id"] for e in kept])
    kept, n = server._filter_evidence_by_district(EV, "", "", {"district": "海淀"}, "policy")
    check("档案兜底：问题与会话都没说区时按档案（海淀）",
          [e["id"] for e in kept] == [3, 4, 5], "保留=%s" % [e["id"] for e in kept])

    # ── 7. 省名兜底（policy 入口零省名按北京）──────────────────
    print("\n── 7. 省名兜底 ──")
    ev_he = [{"id": 1, "title": "河北省义务教育政策",
              "links": [{"url": "https://www.hebeea.edu.cn/a.html", "title": "河北省教育考试院"}]}]
    out = server.append_official_links("见[1]", ev_he, "东城区幼升小怎么报名", [], agent_id="policy")
    check("policy 入口零省名：他省官方域链接不挂", "hebeea" not in out, repr(out))
    ev_bj = [{"id": 1, "title": "北京教育考试院公告",
              "links": [{"url": "https://www.bjeea.cn/html/a.html", "title": "北京教育考试院"}]}]
    out = server.append_official_links("见[1]", ev_bj, "东城区幼升小怎么报名", [], agent_id="policy")
    check("policy 入口零省名：北京官方域链接照挂", "bjeea.cn" in out, repr(out))
    out = server.append_official_links("见[1]", ev_bj, "东城区幼升小怎么报名", [], agent_id="")
    check("非 policy 且零省名：维持旧口径不过滤（对照）", "bjeea.cn" in out, repr(out))

    # ── 8. 日志回归修复（2026-12-18 P1/P3/P4/P5）──────────────
    print("\n── 8. 日志回归修复（P1/P3/P4/P5）──")    # P1：区全称抽取（检索查询拼区用）
    check("P1 区全称：「海淀区（本会话已知）」→ 海淀区",
          server._district_full("海淀区（本会话已知）") == "海淀区",
          server._district_full("海淀区（本会话已知）"))
    check("P1 区全称：简称「东城」→ 东城区",
          server._district_full("东城") == "东城区", server._district_full("东城"))
    check("P1 区全称：「全市」/无区名 → 空",
          server._district_full("全市") == ""
          and server._district_full("幼升小怎么报名") == "")
    # P3：幼小初材料词进政策词表（is_policy/证据预算）
    from layers import rag as _rag
    check("P3 政策词表含四证/社保/务工/非京籍/审核细则",
          all(w in _rag.POLICY_WORDS for w in ("四证", "社保", "务工", "非京籍", "审核细则")),
          str([w for w in ("四证", "社保", "务工", "非京籍", "审核细则")
               if w not in _rag.POLICY_WORDS]))
    # P4：选科—专业—就业提醒按入口排除
    _cc = ((CFG_DATA.get("intent") or {}).get("career_chain") or {})
    check("P4 career_chain 开启（对照前提）", _cc.get("enabled") is True)
    check("P4 policy 入口不追加选科提醒（「就业」不误触发）",
          server._career_chain_note("在京务工就业材料要社保缴到什么时候",
                                    CFG_DATA, agent_id="policy") == "")
    check("P4 admission 入口照常追加（对照）",
          "选科" in server._career_chain_note("在京务工就业材料要社保缴到什么时候",
                                              CFG_DATA, agent_id="admission"),
          str(server._career_chain_note("在京务工就业材料", CFG_DATA, agent_id="admission"))[:60])
    # P5：G-14 未来年份豁免
    from core import refcheck as _rc
    _ev26 = [{"content": "2026年入学政策全文", "year": "2026"}]
    _r1 = _rc.number_check("以上为2026年口径，2027年及以后以官方公布为准", _ev26)
    check("P5 未来年份（2027）不报无据数字", "2027" not in (_r1.get("untraceable") or []),
          str(_r1))
    _r2 = _rc.number_check("按2019年的规定执行", _ev26)
    check("P5 往年年份（2019）照常报", "2019" in (_r2.get("untraceable") or []), str(_r2))
    _r3 = _rc.number_check("2027年以官方公布为准", [])
    check("P5 无资料年份时不豁免（保守）", "2027" in (_r3.get("untraceable") or []), str(_r3))
    # ── 8b. 评审修复回归（2026-12-18，Q01–Q35 评审）──────────────
    print("\n── 8b. 评审修复回归（缺口A/K、P0-2、P2、Q12/Q13、Q03/Q06）──")
    _SRV_SRC = open(os.path.join(ROOT, "server.py"), encoding="utf-8").read()

    # P0-1 缺口 A：「全市」哨兵穿透态
    child_hd = {"district": "海淀区"}
    kept, n = server._filter_evidence_by_district(
        EV, "北京全市幼升小政策", "", child_hd, "policy")
    check("缺口A 问句含「全市」+档案海淀：不按区过滤（5 段全留）",
          n == 0 and len(kept) == 5, "n=%d" % n)
    kept, n = server._filter_evidence_by_district(
        EV, "幼升小怎么报名", "全市", child_hd, "policy")
    check("缺口A 会话区「全市」+档案海淀：不按区过滤",
          n == 0 and len(kept) == 5, "n=%d" % n)
    check("缺口A 哨兵函数 _is_district_all（全市/东城区）",
          server._is_district_all("全市") is True
          and server._is_district_all("东城区") is False)
    check("缺口A P1 拼区带哨兵（_is_district_all(_sess_dq)）",
          "_is_district_all(_sess_dq)" in _SRV_SRC)

    # P1-1 缺口 K：_policy_need 补社保/断缴/补救
    check("缺口K _policy_need：社保题 → True",
          server._policy_need("社保中间断缴一个月还能补救吗", [], CFG_DATA) is True)
    check("缺口K _policy_need：断缴题 → True",
          server._policy_need("社保断缴了还能补救吗", [], CFG_DATA) is True)
    check("缺口K _policy_need：补救题 → True",
          server._policy_need("非京籍社保断缴有什么补救办法", [], CFG_DATA) is True)
    check("缺口K 反例：学习/教养句仍 False",
          server._policy_need("孩子刚入学不适应怎么办", [], CFG_DATA) is False)

    # P1-2 Q12/Q13：裸学段词不再劫走学习/教养题
    for _q in ("小学孩子注意力不集中怎么办", "初中生如何培养学习习惯",
               "孩子上初中总是被同学欺负怎么办", "孩子小学成绩差怎么补"):
        _ag, _how, _why = dispatch._route_by_rule(
            _q, CFG_DATA, list(EXPS.values()), GENERAL)
        check("Q12/Q13 学习/教养题不被学段词劫给 policy：「%s」" % _q,
              (_ag or {}).get("id") != "policy", str((_ag or {}).get("id")))
    for _q, _want in (("东城区幼升小怎么报名、要准备哪些材料？", "policy"),
                      ("非京籍在海淀区小升初需要什么条件？", "policy"),
                      ("中考怎么报名", "policy"),
                      ("高中怎么选科", "admission"),
                      ("高考怎么报名", "admission")):
        _ag, _how, _why = dispatch._route_by_rule(
            _q, CFG_DATA, list(EXPS.values()), GENERAL)
        check("Q12/Q13 回归：政策/选科口径不变「%s」" % _q,
              (_ag or {}).get("id") == _want, str((_ag or {}).get("id")))

    # P2 官方域 aliases 子串漏洞 → 域后缀/标签匹配
    check("P2 拒仿冒后缀 beijing.evil.com",
          _ws.domain_in_province("beijing.evil.com", ["北京"]) is False)
    check("P2 拒仿冒后缀 shanghai-news.com",
          _ws.domain_in_province("shanghai-news.com", ["上海"]) is False)
    check("P2 放行 www.shanghai.gov.cn（.shanghai. 标签）",
          _ws.domain_in_province("www.shanghai.gov.cn", ["上海"]) is True)
    check("P2 拒 shanghai.gov.cn 裸主域（安全侧不挂链；www 形态见上条放行）",
          _ws.domain_in_province("shanghai.gov.cn", ["上海"]) is False)
    check("P2 放行 www.bjeea.cn（子域后缀）",
          _ws.domain_in_province("www.bjeea.cn", ["北京"]) is True)
    check("P2 拒 notbeijing.gov.cn（伪后缀）",
          _ws.domain_in_province("notbeijing.gov.cn", ["北京"]) is False)

    # P2 主题词子串去重 + 承接词剥离
    _fq = _ws.followup_query("那材料呢", "非京籍在海淀区小升初需要什么条件")
    _tok = _fq.split()
    check("P2 主题词子串去重：非京籍/京籍 不互挤配额",
          "非京籍" in _tok and "京籍" not in _tok, repr(_fq))
    check("P2 承接词剥离：那西城呢 查询不含「那」/「呢」",
          "那" not in _ws.followup_query("那西城呢", "东城区幼升小怎么报名")
          and "呢" not in _ws.followup_query("那西城呢", "东城区幼升小怎么报名"))

    # P0-2 拆分链路三断点
    from layers.intake import split as _split
    _sys = _split._SPLIT_SYSTEM
    check("P0-2 拆分提示词含 policy 领域", "policy" in _sys and "升学" in _sys)
    check("P0-2 拆分提示词 admission 收窄为高中选科", "高中" in _sys)
    check("P0-2 拆分子路 session_district 不再传空（调用跨行，按片段匹配）",
          "_filter_evidence_by_district(" in _SRV_SRC
          and 'ev, it["query"], session_district, child' in _SRV_SRC)
    check("P0-2 拆分调用处传入会话区 district",
          '(sess_ctx or {}).get("district") or ""' in _SRV_SRC)
    check("P0-2 _chat_split 传 agent_id 给 _career_chain_note",
          "agent_id=_split_agent_id)" in _SRV_SRC)
    check("P0-2 _chat_split 传 agent_id 给 append_official_links",
          _SRV_SRC.count("agent_id=_split_agent_id)") >= 2)

    # Q03/Q06 预期修正：缺 stage/hukou 槽位不生成追问表单
    from layers.intake.slots import judge_slots as _js
    from layers.intake.conditions import condition_mode as _cm
    _sl, _miss, _tr, _ctx = _js(EXPS["policy"], "东城区幼升小怎么报名",
                                {}, CFG_DATA)
    check("Q03 缺 hukou/grade 计入 missing（stage 由「幼升小」填，不当成已填）",
          {"hukou", "grade"} <= {m["key"] for m in _miss}, str(_miss))
    check("Q03 缺槽不触发条件核对（condition_mode False，故不下发表单）",
          _cm("东城区幼升小怎么报名", EXPS["policy"], CFG_DATA) is False)
    _sl2, _miss2, _tr2, _ctx2 = _js(EXPS["policy"], "中考怎么报名",
                                    {"grade": "高二"}, CFG_DATA)
    check("Q06 无档案缺 district 计入 missing",
          "district" in {m["key"] for m in _miss2}, str(_miss2))

    # P2 上海区级官方域补数据
    _pj = json.load(open(os.path.join(ROOT, "data", "province_official.json"),
                         encoding="utf-8"))
    _sh = (_pj.get("上海") or {}).get("domains") or []
    check("P2 上海区级官方域已补（≥16 个 .shanghai.gov.cn）",
          sum(1 for d in _sh if ".shanghai.gov.cn" in d) >= 16, str(_sh))

    # ── 9. 官方原文溯源（ADR-0094：A 数据清单 + B 正文兜底）────
    print("\n── 9. 官方原文溯源（ADR-0094）──")
    RUKU = os.path.abspath(os.path.join(ROOT, "..", "doc", "ruku", "升学政策", "rag溯源"))
    SP = os.path.join(RUKU, "sources.jsonl")
    MP = os.path.join(RUKU, "rag入库包", "入库清单.jsonl")
    check("A：溯源清单两文件存在", os.path.isfile(SP) and os.path.isfile(MP),
          "%s / %s" % (SP, MP))
    srcs = [json.loads(l) for l in open(SP, encoding="utf-8") if l.strip()]
    man = [json.loads(l) for l in open(MP, encoding="utf-8") if l.strip()]
    check("A：sources 580 条、入库清单 628 条（628 篇全覆盖）",
          len(srcs) == 580 and len(man) == 628, "%d / %d" % (len(srcs), len(man)))
    ids = {s["src_id"] for s in srcs}
    bad = [m["file"] for m in man if any(i not in ids for i in (m.get("src_ids") or []))]
    check("A：manifest 的 src_ids 全部能在 sources 里解析", not bad, str(bad[:3]))
    withurl = sum(1 for m in man if m.get("src_ids"))
    check("A：622/628 篇有原文链接（6 篇真无链接，走 B 或明说）",
          withurl == 622, str(withurl))
    check("A：src_id 用 P- 前缀（不与选科 S-xx 撞号）",
          all(s["src_id"].startswith("P-") for s in srcs))
    check("A：无占位机关名（（待确认）已清洗）",
          not any("待确认" in (s.get("issuer") or "") for s in srcs))
    # 桥接真实加载（顶层只 import stdlib；QC_REEXEC 跳过 Windows re-exec）
    os.environ["QC_REEXEC"] = "1"
    os.environ["KB_SOURCE_DIR"] = os.pathsep.join(
        [r"D:\项目\261111高中选科\kb", RUKU])
    sys.path.insert(0, os.path.join(ROOT, "..", "rag", "kotaemon"))
    import rag_bridge as _rb  # noqa: E402
    _f = "01-东城区教育委员会关于印发《东城区2026年义务教育阶段入学工作实施细则》的通知.md"
    _org, _no, _date, _cred, _links = _rb.fmt_kb_meta(_rb.kb_source_meta(_f) or {})
    check("A：桥接按文件名命中政策清单并出 links",
          bool(_links) and "bjdch.gov.cn" in _links[0]["url"], str(_links))
    check("A：依据链五字段补齐（机关/文号/日期）",
          _org == "北京市东城区教育委员会" and "东教发" in _no and _date == "2026-04-28",
          "%s | %s | %s" % (_org, _no, _date))
    check("A：多目录合并后选科清单仍命中（对照）",
          bool(_rb.kb_source_meta("01-001_1.1一句话定义.md")))
    check("B：引用行「原文：」抽出",
          [l["url"] for l in _rb._body_source_links("> 原文：https://www.bjeea.cn/a.html")]
          == ["https://www.bjeea.cn/a.html"])
    check("B：表格/裸链接不抽（安全侧）",
          _rb._body_source_links("| 参考 | https://www.dcks.org.cn/x.html |\n裸 https://e.com/y") == [])
    check("B：去重 + 上限 3 条",
          len(_rb._body_source_links(
              "原文URL: https://a.gov.cn/1\n原文URL: https://a.gov.cn/1\n"
              "原文URL: https://a.gov.cn/2\n原文URL: https://a.gov.cn/3\n"
              "原文URL: https://a.gov.cn/4")) == 3)
    from core import websearch as _ws2
    need = ("dcks.org.cn", "xckszx.cn", "bjhdedu.cn", "ftedu.cn", "sjsedu.cn",
            "tzkszx.cn", "cyks.org.cn", "bjsjs.gov.cn")
    check("省闸门：北京区考试中心/教育云域已入表",
          all(_ws2.domain_in_province(d, ["北京"]) for d in need),
          str([d for d in need if not _ws2.domain_in_province(d, ["北京"])]))

    # ── 汇总 ─────────────────────────────────────────────────
    print("\n" + "=" * 50)
    if FAIL:
        print("失败 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        sys.exit(1)
    print("全部通过（%d 项断言）" % len(OK))


if __name__ == "__main__":
    main()
