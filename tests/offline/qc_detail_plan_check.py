#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""详细规划针对性链（ADR-0055）：PlanBrief / 课程地图 / 分级查询 / 专用提示词 / 答案校验。

用法：python qc_detail_plan_check.py（离线，不调模型、不联网、不起 HTTP 服务）。
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from core import plan_brief, curriculum, plan_check, plan_pipeline, plan_queries
from layers.compose.prompt import build_messages

FAIL = []
OK = []
CHILD = {"id": "qa", "name": "验收娃", "grade": "高二", "province": "北京",
         "district": "海淀区", "grade_since": 2026}


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print("✅ %s" % name)
    else:
        FAIL.append(name)
        print("❌ %s%s" % (name, ("  " + detail) if detail else ""))


def entry(subject, book, chapter, points, edition):
    return {"subject": subject, "book": book, "chapter": chapter,
            "knowledge_points": points, "edition": edition,
            "source": "local-test", "optional": False, "term": "test", "score": 1}


def main():
    # ── 课程地图 ──────────────────────────────────────────────
    check("课程地图：高二有本地地图", curriculum.has_map("高二"))
    math = curriculum.lookup("高二", "数学", "导数")
    check("课程地图：高二数学导数命中第五章",
          bool(math) and "第五章" in math[0]["chapter"] and
          "导数的概念及其几何意义" in math[0]["knowledge_points"],
          json.dumps(math[:1], ensure_ascii=False))
    chn = curriculum.lookup("高二", "语文", "文言文")
    check("课程地图：文言文命中选择性必修上册第二单元",
          any("第二单元" in x["chapter"] and "选择性必修上册" in x["book"] for x in chn),
          json.dumps([x["chapter"] for x in chn], ensure_ascii=False))
    eng = curriculum.lookup("高二", "英语", "")
    check("课程地图：英语有单元知识点", bool(eng) and bool(eng[0]["knowledge_points"]))

    # ── 全学段课程地图（ADR-0058）─────────────────────────────
    # 12 个年级全有地图 + 结构合法（subjects/books/chapters/source/知识点）。
    # 结构不合法会在 clone 机上静默退化成空地图，必须在这里拦住。
    all_grades = ["一年级", "二年级", "三年级", "四年级", "五年级", "六年级",
                  "初一", "初二", "初三", "高一", "高二", "高三"]
    struct_bad = []
    for g in all_grades:
        d = curriculum.load(g)
        if not curriculum.has_map(g) or not d.get("subjects"):
            struct_bad.append("%s 无地图或 subjects 空" % g)
            continue
        for subj, pack in d["subjects"].items():
            if not (pack.get("books") or []):
                struct_bad.append("%s %s 无 books" % (g, subj))
            for b in pack.get("books") or []:
                if not b.get("source"):
                    struct_bad.append("%s %s %s 缺 source" % (g, subj, b.get("book")))
                for ch in b.get("chapters") or []:
                    if not (ch.get("knowledge_points") or []):
                        struct_bad.append("%s %s %s 章节无知识点" % (g, subj, ch.get("chapter")))
    check("全学段地图：12 个年级全部有地图且结构合法", not struct_bad,
          "；".join(struct_bad[:5]))
    # 双形态年级（explicit_grade 抓「3年级/7年级」、档案存「三年级/初一」）都要命中同一地图
    check("全学段地图：双形态年级命中（3年级/7年级）",
          curriculum.has_map("3年级") and curriculum.has_map("7年级") and
          curriculum._file_key("3年级") == "primary3" and
          curriculum._file_key("7年级") == "junior1")
    # 规划类各年级语数英都有教材锚点
    brief_bad = [g for g in all_grades
                 if len(curriculum.for_brief({"grade": g, "subjects": ["数学", "语文", "英语"]})) < 3]
    check("全学段地图：各年级规划类三科都有条目", not brief_bad, "；".join(brief_bad))
    # 幼儿园/学龄前没有教材地图（学龄前走 age_action 里程碑路径，不套学段课程）
    check("全学段地图：幼儿园/学龄前不进地图（age 路径保留）",
          not curriculum.has_map("幼儿园小班") and not curriculum.has_map("幼儿园大班") and
          not curriculum.has_map("学龄前"))
    # 能力项：初一听力命中板块、小学无 ability（无板块化题型概念）
    check("全学段地图：初一听力 ability 命中板块",
          bool(curriculum.ability("初一", "听力")) and
          "Section A" in curriculum.ability("初一", "听力").get("chapter", ""))
    check("全学段地图：小学无 ability（章节锚点够用）",
          not curriculum.ability("3年级", "听力") and not curriculum.ability("一年级", "写作"))

    # ── PlanBrief ─────────────────────────────────────────────
    b_plan = plan_brief.build_brief("孩子寒假学习规划，帮我排一个时间表", CHILD)
    check("PlanBrief：寒假规划拆出高二/寒假/三科",
          b_plan["grade"] == "高二" and b_plan["scene"] == "寒假" and
          set(["数学", "语文", "英语"]).issubset(set(b_plan["subjects"])) and
          b_plan["kind"] == "plan", json.dumps(b_plan, ensure_ascii=False)[:300])
    check("PlanBrief：寒假规划课程地图覆盖三科",
          any(x["subject"] == "数学" for x in b_plan["curriculum"]) and
          any(x["subject"] == "语文" for x in b_plan["curriculum"]) and
          any(x["subject"] == "英语" for x in b_plan["curriculum"]))

    b_diff = plan_brief.build_brief("高二数学导数怎么学", CHILD)
    check("PlanBrief：导数题拆出主题/题型",
          b_diff["grade"] == "高二" and b_diff["subject"] == "数学" and
          b_diff["topic"] == "导数" and b_diff["kind"] == "problem", json.dumps(b_diff, ensure_ascii=False)[:300])
    check("PlanBrief：导数题落到选必二第五章",
          any("第五章" in x["chapter"] for x in b_diff["curriculum"]))
    check("PlanBrief：导数知识点不是空表",
          "导数的概念及其几何意义" in (b_diff.get("knowledge_points") or []))

    b_wen = plan_brief.build_brief("高二语文文言文虚词怎么补", CHILD)
    check("PlanBrief：文言文题拆出主题并命中篇目单元",
          b_wen["topic"] == "文言文" and b_wen["subject"] == "语文" and
          any("第二单元" in x["chapter"] for x in b_wen["curriculum"]),
          json.dumps([x["chapter"] for x in b_wen["curriculum"]], ensure_ascii=False))

    b_bridge = plan_brief.build_brief("孩子高二，初中数学没打好怎么补", CHILD)
    check("PlanBrief：初中衔接被标记 bridge/needs_topic",
          b_bridge["bridge"] is True and b_bridge["needs_topic"] is True)
    check("PlanBrief：初中衔接不拿高二章节凑教材锚点", b_bridge["curriculum"] == [],
          json.dumps([x["chapter"] for x in b_bridge["curriculum"]], ensure_ascii=False))
    q_bridge = plan_queries.build_plan_queries(b_bridge, b_bridge["curriculum"])
    k_bridge = [x["kind"] for x in q_bridge]
    check("分级查询：衔接类先查衔接点/补法/初中底子",
          k_bridge[:3] == ["bridge", "plan", "knowledge"], json.dumps(q_bridge, ensure_ascii=False))

    # ── 分级查询 ──────────────────────────────────────────────
    q_plan = plan_queries.build_plan_queries(b_plan, b_plan["curriculum"])
    kinds = [x["kind"] for x in q_plan]
    check("分级查询：规划类含 plan+textbook，条数 4",
          kinds.count("plan") == 1 and kinds.count("textbook") >= 3 and len(q_plan) == 4,
          json.dumps(q_plan, ensure_ascii=False))
    q_diff = plan_queries.build_plan_queries(b_diff, b_diff["curriculum"])
    kinds2 = [x["kind"] for x in q_diff]
    check("分级查询：问题类含 knowledge/textbook/solution",
          all(k in kinds2 for k in ("knowledge", "textbook", "solution")),
          json.dumps(q_diff, ensure_ascii=False))
    check("分级查询：导数问题查询里带导数",
          any("导数" in x["query"] for x in q_diff))
    q_wen = plan_queries.build_plan_queries(b_wen, b_wen["curriculum"])
    check("分级查询：文言文问题查询里带虚词/文言文",
          any("虚词" in x["query"] or "文言文" in x["query"] for x in q_wen))

    # ── 专用提示词 ────────────────────────────────────────────
    ev = [{"id": 1, "title": "导数教材目录", "content": "第五章 一元函数的导数及其应用",
           "web_kind": "教材"}]
    msgs = build_messages("高二数学导数怎么学",
                          {"id": "learning", "name": "学习规划师", "persona": "学业规划", "slots": []},
                          CHILD, {}, ev, {"status": "ok"}, "GENERAL",
                          mode="detail_plan", brief=b_diff, curriculum=b_diff["curriculum"])
    system = msgs[0]["content"]
    check("专用提示词：走 detail_plan 骨架，不是通用四段",
          "问题定位" in system and "教材对应" in system and "能力定位" not in system and
          "第五章" in system and "高二" in system)
    check("专用提示词：占位符全部替换",
          "{brief_block}" not in system and "{curriculum_block}" not in system and
          "{skeleton}" not in system and "{edition_note}" not in system)

    msgs_plan = build_messages("孩子寒假学习规划，帮我排一个时间表",
                               {"id": "learning", "name": "学习规划师", "persona": "学业规划", "slots": []},
                               CHILD, {}, ev, {"status": "ok"}, "GENERAL",
                               mode="detail_plan", brief=b_plan, curriculum=b_plan["curriculum"])
    sys_plan = msgs_plan[0]["content"]
    check("专用提示词：多学科版本说明不拿数学版本套全科",
          "部编版" in sys_plan and "人教版" in sys_plan and "先按人教A版算，学校版本不同告诉我" not in sys_plan,
          sys_plan[sys_plan.index("教材版本说明"):sys_plan.index("教材版本说明") + 120])

    msgs_diff = build_messages("高二数学导数怎么学",
                               {"id": "learning", "name": "学习规划师", "persona": "学业规划", "slots": []},
                               CHILD, {}, ev, {"status": "ok"}, "GENERAL",
                               mode="detail_plan", brief=b_diff, curriculum=b_diff["curriculum"])
    sys_diff = msgs_diff[0]["content"]
    check("专用提示词：单学科版本说明保留「先按人教A版算」",
          "先按人教A版算，学校版本不同告诉我" in sys_diff)
    check("专用提示词：本次类型与规则占位符都替换",
          "本次类型：问题类" in sys_diff and "{kind_rule_4}" not in sys_diff and
          "本次类型：规划类" in sys_plan)

    # ── 答案校验 ──────────────────────────────────────────────
    generic = "## 总体建议\n\n高二要查漏补缺，制定计划，多做题，根据孩子情况安排。"
    r_gen = plan_check.check(generic, b_diff, ev, b_diff["curriculum"])
    check("答案校验：通用答案被拦（年级/教材/问题链/黑名单）",
          not r_gen["ok"] and any("通用黑名单" in x for x in r_gen["failed"]) and
          any("课程/教材锚点" in x for x in r_gen["failed"]),
          json.dumps(r_gen["failed"], ensure_ascii=False))

    table = ("| 周次 | 重点 | 完成量 | 检查方式 |\n"
             "| --- | --- | --- | --- |\n"
             "| 第1周 | 上海 | 1 | 查 |\n| 第2周 | 上海 | 2 | 查 |\n"
             "| 第3周 | 上海 | 3 | 查 |\n| 第4周 | 上海 | 4 | 查 |\n"
             "| 第5周 | 上海 | 5 | 查 |\n")
    day = ("| 时段 | 任务 | 时长 | 检查方式 |\n"
           "| --- | --- | --- | --- |\n"
           "| 早 | 数学 | 20 | 查 |\n| 中 | 数学 | 20 | 查 |\n"
           "| 晚 | 数学 | 20 | 查 |\n| 夜 | 数学 | 20 | 查 |\n"
           "| 周末 | 数学 | 20 | 查 |\n")
    good = ("高二数学导数先抓概念—运算—单调性。\n\n"
            "## 问题定位：高二 数学 导数\n\n"
            "对应 [C1] 第五章，[C2] 5.2 导数的运算。\n\n" + table + "\n" + day +
            "\n## 要补的知识点\n\n导数的概念及其几何意义、导数的四则运算法则。\n\n"
            "## 教材对应\n\n第五章 一元函数的导数及其应用。\n\n"
            "## 解题步骤\n\n1. 写定义域 2. 求导 3. 定号 4. 极值\n\n"
            "## 一个例题\n\n只讲思路。\n\n## 练习与检查\n\n做完对照课本。")
    r_good = plan_check.check(good, b_diff, ev, b_diff["curriculum"])
    check("答案校验：完整针对性答案通过", r_good["ok"], json.dumps(r_good["failed"], ensure_ascii=False))

    bad_tail = plan_check.check(good + "\n\n适合", b_diff, ev, b_diff["curriculum"])
    check("答案校验：截断结尾被拦", not bad_tail["ok"] and
          any("结尾不完整" in x for x in bad_tail["failed"]))

    purged, dropped = plan_check.purge_template(good + "\n\n需要说明的是，以上内容仅供参考，如有疑问可以继续提问。")
    check("答案清理：删掉礼貌尾巴，正文不动",
          dropped == 1 and purged.startswith("高二数学导数先抓概念") and "需要说明的是" not in purged,
          "dropped=%d" % dropped)

    gap = plan_check.gap_version(b_diff, b_diff["curriculum"], ev, r_gen)
    check("缺口版：三段齐全", all(x in gap for x in ("目前能确定", "还缺什么", "下一步怎么确认")))
    check("缺口版：先给这周能做的动作，不只列缺什么",
          "这周先做这三步" in gap and "限时" in gap)

    # ADR-0059：有地图年级 [C] 引用是硬性——缺口声明不能再替代（golden 实测
    # h2-wenyan/h2-composition 零 [C] 靠一句缺口过关）；无地图维持旧口径。
    no_c = plan_check.check(good.replace("[C1]", "第五章").replace("[C2]", "5.2"),
                            b_diff, ev, b_diff["curriculum"])
    check("答案校验：有地图零 [C] 引用被拦（缺口声明不能替代）",
          not no_c["ok"] and any("课程地图引用不足" in x for x in no_c["failed"]),
          json.dumps(no_c["failed"], ensure_ascii=False)[:200])
    b_nomap = {"grade": "高一", "kind": "plan", "subjects": ["数学", "语文", "英语"]}
    keep_c = plan_check.check(good.replace("高二", "高一", 1), b_nomap, [], [])
    check("答案校验：无地图（entries 空）缺口声明口径不变",
          "课程地图引用不足" not in "；".join(keep_c.get("failed") or []))

    # ── 学段适配器（地图缺失时的确定性兜底）────────────────────────
    # ADR-0058 全学段地图落地后，高一/高三/初三/小学都有真实地图，这段测的是
    # 「地图文件缺失/损坏」时的兜底链路本身：显式传空 entries 模拟无地图。
    for q, g_want in [("高一寒假学习规划", "高一"), ("高三数学怎么冲刺", "高三"),
                      ("初三寒假怎么安排复习", "初三"), ("小学六年级语文怎么规划", "6年级"),
                      ("初一开学怎么规划", "初一"), ("初二数学跟不上怎么规划", "初二")]:
        b_s = plan_brief.build_brief(q, CHILD)
        e_s = []
        t_s = plan_check.gap_action(b_s, e_s, [])
        r_s = plan_check.check(t_s, b_s, [], e_s)
        check("学段适配器：%s 地图缺失时仍有可验收的周表+日表" % g_want,
              b_s.get("grade") == g_want and r_s["ok"], json.dumps(r_s["failed"], ensure_ascii=False))
    b_k = plan_brief.build_brief("幼儿园中班启蒙怎么做", {"grade": "幼儿园中班"})
    check("学段适配器：没有对应节点时不硬编", plan_check.gap_action(b_k, [], []) == "")
    check("学段适配器：初一初二兜底不再空转（ADR-0058）",
          bool(plan_check.stage_hints("初一")) and bool(plan_check.stage_hints("初二")) and
          "初一" in plan_check._STAGE_NODES and "初二" in plan_check._STAGE_ANCHORS)

    # ── 学龄前启蒙（不许拿档案高二顶替）──────────────────────────
    b_age = plan_brief.build_brief("三到六岁的孩子怎么启蒙", CHILD)
    check("启蒙类：不按档案年级作答",
          b_age["kind"] == "age" and not b_age["grade"] and b_age["age_slot"] == "三到六岁",
          json.dumps({k: b_age[k] for k in ("kind", "grade", "age_slot")}, ensure_ascii=False))
    t_age = plan_check.age_action(b_age)
    r_age = plan_check.check(t_age, b_age, [], [])
    check("启蒙类：分龄动作表过校验", r_age["ok"], json.dumps(r_age["failed"], ensure_ascii=False))
    leak = plan_check.check("高二数学先按人教A版第一章推进，查漏补缺，制定计划。", b_age, [], [])
    check("启蒙类：出现高二就判失败", not leak["ok"] and
          any("中学年级" in x for x in leak["failed"]))
    b_keep = plan_brief.build_brief("高二数学导数怎么学", CHILD)
    check("启蒙判定不误伤正常年级问题", b_keep["kind"] == "problem" and b_keep["grade"] == "高二")

    # ── 无课程地图年级：DSH 式具体答案能过，通用答案仍要拦 ────────
    b_g1c = plan_brief.build_brief("高一寒假学习规划", CHILD)
    dsh_like = chr(10).join([
        "## 高一这个寒假怎么排",
        "",
        "高一上学期的函数与集合是底子，寒假先补必修一的三角函数与一元二次函数。",
        "语文抓必修上册的古诗词诵读和文言实词，英语过必修第一册的词汇与语法。",
        "",
        "| 周次 | 重点 | 完成量 |",
        "| --- | --- | --- |",
        "| 第 1 周 | 必修一函数 | 3 讲 |",
        "| 第 2 周 | 三角函数 | 2 讲 |",
        "| 第 3 周 | 古诗文 | 每天 15 分钟 |",
        "| 第 4 周 | 词汇 | 每天 30 词 |",
        "| 第 5 周 | 复盘 | 一套卷 |",
        "",
        "| 时段 | 任务 |",
        "| --- | --- |",
        "| 早读 | 古诗文默写 |",
        "| 上午 | 数学函数 |",
        "| 下午 | 英语词汇 |",
        "| 晚上 | 错题 |",
        "| 睡前 | 复盘 |",
        "",
        "资料缺口：本地没有高一的章节表，上面的顺序以学校本学期课本为准。",
        "档案写的是高二，这里按高一写。",
    ])
    r_dsh_like = plan_check.check(dsh_like, b_g1c, [], [])
    check("无地图年级：DSH 式具体答案能过校验（不再被旧口径判死）",
          r_dsh_like["ok"] and r_dsh_like["metrics"]["curriculum_anchor_count"] >= 3 and
          r_dsh_like["metrics"]["target_grade_mismatch"] == 0,
          json.dumps(r_dsh_like["failed"], ensure_ascii=False))
    r_neg = plan_check.check(dsh_like + chr(10) + "当日复盘：写清楚，不出现“多做题”这类空话。",
                             b_g1c, [], [])
    check("黑名单：引号里的自我约束不算通用建议",
          r_neg["ok"] and r_neg["metrics"]["generic_blacklist_count"] == 0,
          json.dumps(r_neg["failed"], ensure_ascii=False))
    # 提示词与校验共用同一份学段主线：没有地图时把主线写进提示词，别让模型自由发挥
    msgs_h1 = build_messages("高一寒假学习规划", {"id": "learning"}, CHILD, {}, [], {},
                             "answer", {}, {}, mode="detail_plan", brief=b_g1c, curriculum=[])
    sys_h1 = msgs_h1[0]["content"]
    check("无地图年级：提示词带上同年级主线（与校验同源）",
          "同年级通用主线" in sys_h1 and "集合与常用逻辑用语" in sys_h1 and
          "必修第一册" in sys_h1, sys_h1[:200])

    generic_g1 = "高一寒假要抓函数、阅读、词汇三件事。资料缺口：本地没有课程地图，以学校本学期课本为准。"
    r_gen = plan_check.check(generic_g1, b_g1c, [], [])
    check("无地图年级：通用答案仍然被拦（锚点/表/年级次数）", not r_gen["ok"],
          json.dumps(r_gen["failed"], ensure_ascii=False)[:200])

    # ── 流水线开关 ────────────────────────────────────────────
    cfg = {"intent": {"deep_plan": {"max_tokens": 1200, "timeout": 30,
                                    "check": {"enabled": False, "max_retry": 0},
                                    "dsh": {"enabled": False}}}}
    orig_local = plan_pipeline._local
    try:
        plan_pipeline._local = lambda *a, **k: generic
        r_off = plan_pipeline.generate(cfg, "t-off", [{"role": "user", "content": "x"}],
                                       b_diff, ev, b_diff["curriculum"])
        check("流水线：check.enabled=false 不因通用答案失败",
              r_off["ok"] is True and r_off["engine"] == "local" and
              r_off["result"]["metrics"].get("check") == "disabled",
              json.dumps(r_off, ensure_ascii=False)[:300])
        cfg["intent"]["deep_plan"]["check"] = {"enabled": True, "max_retry": 0}
        r_gap = plan_pipeline.generate(cfg, "t-gap", [{"role": "user", "content": "x"}],
                                       b_diff, ev, b_diff["curriculum"])
        check("流水线：check.enabled=true、max_retry=0 失败走缺口版",
              r_gap["gap"] is True and r_gap["engine"] == "gap" and
              "目前能确定" in r_gap["text"])
        # 地图缺失时（显式空 entries 模拟）：模型给通用答案必须由适配器接住，
        # 而不是掉进缺口版。全学段地图落地后此路径只在文件缺失/损坏时触发。
        b_g1 = plan_brief.build_brief("高一寒假学习规划", CHILD)
        e_g1 = []
        r_ad = plan_pipeline.generate(cfg, "t-ad", [{"role": "user", "content": "x"}],
                                      b_g1, [], e_g1)
        check("流水线：地图缺失时由适配器接住（周表+日表+课本主线）",
              r_ad["ok"] is True and r_ad["engine"] == "adapter" and
              "| 周次" in r_ad["text"] and "| 时段" in r_ad["text"],
              json.dumps(r_ad["result"]["failed"], ensure_ascii=False)[:300])
    finally:
        plan_pipeline._local = orig_local

    print("\n%d/%d passed" % (len(OK), len(OK) + len(FAIL)))
    if FAIL:
        print("FAILED: " + "；".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
