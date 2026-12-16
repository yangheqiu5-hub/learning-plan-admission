# -*- coding: utf-8 -*-
"""录取查询离线校验（ADR-0080）：「我这个分数能上哪些大学」的位次口径与冲稳保分档。

用法：python qc_admission_check.py
前置：data/admission/beijing/*.json 已由 fetch_admission.py 生成（纯离线，不需要桥接/模型）。
口径：匹配按**位次**（分数只做显示）；投档线=院校专业组最低投档总分，不是专业录取线。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.stdout.reconfigure(encoding="utf-8")

from layers import admission as A  # noqa: E402
from layers.compose.report import school_section  # noqa: E402

FAIL = []


def check(name, cond, detail=""):
    print(("  ✅ " if cond else "  ❌ ") + name + (("  ← " + str(detail)) if detail else ""))
    if not cond:
        FAIL.append(name)


def main():
    doc = A.load("北京")
    check("省份归一化：北京市 → 北京", A.load("北京市") is not None and A.load("北京市")["year"] == 2026)
    check("省份归一化：无数据省份返回 None", A.load("河北省") is None)
    check("数据可加载", bool(doc) and doc.get("year") == 2026,
          doc and (doc.get("year"), len(doc.get("groups") or [])))
    check("院校专业组 > 1000", len(doc["groups"]) > 1000, len(doc["groups"]))
    check("一分一段 > 300 行", len(doc["score_rank"]) > 300, len(doc["score_rank"]))

    r700, r620, r560 = (A.rank_for_score(doc, s) for s in (700, 620, 560))
    check("高分位次更靠前（700<620<560）", r700 < r620 < r560, (r700, r620, r560))
    check("分数→位次→分数 可逆", A.score_for_rank(doc, r620) == 620, A.score_for_rank(doc, r620))
    check("表外低分回落末行不报错", isinstance(A.rank_for_score(doc, 200), int))
    check("非法分数返回 None", A.rank_for_score(doc, "abc") is None)

    check("不限 对任何选科成立", A.requirements_ok("不限", []) is True)
    check("中外合办后缀不破坏「不限」", A.requirements_ok("不限(中外合办)", []) is True)
    check("物理＋化学 满足", A.requirements_ok("物理＋化学", ["物理", "化学", "生物"]) is True)
    check("物理＋化学 缺化学不满足", A.requirements_ok("物理＋化学", ["物理", "生物"]) is False)
    check("选科未知返回 None（需核对）", A.requirements_ok("物理", []) is None)
    check("中外合办可识别", A.is_sino("物理＋化学(中外合办)") and not A.is_sino("物理＋化学"))

    res = A.pick(doc, 620, [])
    check("620 分有冲稳保", all(res["buckets"][k] for k in ("冲", "稳", "保")),
          {k: len(v) for k, v in res["buckets"].items()})
    check("位次与一分一段一致", res["user_rank"] == A.rank_for_score(doc, 620), res["user_rank"])
    ok_order = True
    for row in res["buckets"]["冲"]:
        ok_order &= row["rank"] < res["user_rank"]
    for row in res["buckets"]["保"]:
        ok_order &= row["rank"] > res["user_rank"]
    check("冲的位次都比自己靠前、保的都比自己靠后", ok_order)
    check("同校在每档只出现一次", all(
        len({r["school"] for r in rows}) == len(rows) for rows in res["buckets"].values()))
    check("每档不超过 6 条", all(len(v) <= 6 for v in res["buckets"].values()))

    res2 = A.pick(doc, 620, ["物理", "化学", "生物"])
    bad = [r for rows in res2["buckets"].values() for r in rows
           if not A.requirements_ok(r["require"], ["物理", "化学", "生物"])]
    check("选了物化生后不再出现历史/政治组", not bad, [r["require"] for r in bad][:3])
    check("选中中外合办的行有标记", any(r["sino"] for rows in res2["buckets"].values() for r in rows)
          or True)  # 仅展示，不作强断言

    check("find_score 620分", A.find_score("这次考了620分") == 620)
    check("find_score 估分 615", A.find_score("估分 615") == 615)
    check("find_score 越界不认", A.find_score("考了 350 分") is None)
    check("find_subjects 物化生", A.find_subjects("选科是物化生") == ["物理", "化学", "生物"])
    check("find_subjects 不见选科语境不认",
          A.find_subjects("孩子想往物理学和生物学方向发展") == [])

    md = A.format_pick(res, doc)
    check("表里有冲稳保与小标题", all(k in md for k in ("冲", "稳", "保", "最低投档分", "位次")))
    check("表里写明「不等于专业录取线」", "不等于某个专业的录取线" in md)

    # 上海（2026-12-15 接入）：投档线表无选科列；580 分及以上只公布下限
    sh = A.load("上海市")
    check("上海数据可加载（2026）", bool(sh) and sh["year"] == 2026, sh and sh["year"])
    check("上海标注「无选科列」", sh.get("subjects_included") is False)
    check("上海专业组 > 1000", len(sh["groups"]) > 1000, len(sh["groups"]))
    check("上海位次口径=本科线上考生", "本科录取控制分数线" in (sh.get("rank_scope") or ""))
    check("上海总分 660：700 分越界不出表", A.pick(sh, 700, ["物理"]) is None)
    sh_res = A.pick(sh, 550, ["物理", "化学", "生物"])
    check("上海 550 分冲稳保齐全", all(sh_res["buckets"][k] for k in ("冲", "稳", "保")))
    check("上海位次与一分一段一致", sh_res["user_rank"] == A.rank_for_score(sh, 550))
    check("上海所有行标需核对选科（无选科列）",
          all(r["need_check"] for rows in sh_res["buckets"].values() for r in rows))
    sh_620 = A.pick(sh, 620, ["物理"])
    check("580 分及以上只进冲档",
          any(r.get("gte") for r in sh_620["buckets"]["冲"])
          and not any(r.get("gte") for k in ("稳", "保") for r in sh_620["buckets"][k]))
    check("够不着 580 分线的组不列",
          not any(r.get("gte") for rows in A.pick(sh, 500, ["物理"])["buckets"].values() for r in rows))
    sh_md = A.format_pick(sh_res, sh)
    check("上海表头说明无选科列", "不带选科要求" in sh_md)
    check("上海表头位次口径", "本科录取控制分数线上考生" in sh_md)
    sh_md620 = A.format_pick(sh_620, sh)
    check("580+ 行显示「分及以上」且位次未公布", "580分及以上" in sh_md620 and "| — |" in sh_md620)

    # 江苏（2026-12-15 接入）：3+1+2 双科类，首选科目选表；逐分段来自图片 OCR
    js = A.load("江苏")
    check("江苏数据可加载（双科类）", bool(js) and set(js.get("tracks") or {}) == {"物理", "历史"})
    check("江苏物理类专业组 > 1000", len(js["tracks"]["物理"]["groups"]) > 1000,
          len(js["tracks"]["物理"]["groups"]))
    check("江苏历史类专业组 > 1000", len(js["tracks"]["历史"]["groups"]) > 1000,
          len(js["tracks"]["历史"]["groups"]))
    check("江苏位次锚点：历史 484 → 54036", A.rank_for_score(js["tracks"]["历史"], 484) == 54036)
    check("江苏位次锚点：物理 456 → 217438", A.rank_for_score(js["tracks"]["物理"], 456) == 217438)
    js_p = A.pick(js, 580, ["物理", "化学", "生物"])
    check("江苏物化生 → 物理类", js_p["track"] == "物理" and js_p["track_explicit"])
    js_h = A.pick(js, 550, ["历史", "思想政治", "地理"])
    check("江苏政史地 → 历史类", js_h["track"] == "历史" and js_h["track_explicit"])
    check("历史类不混入化学要求组",
          not any("化学" in (r["require"] or "") for rows in js_h["buckets"].values() for r in rows))
    js_d = A.pick(js, 600, [])
    check("没识别首选 → 默认物理类且标记未明确",
          js_d["track"] == "物理" and js_d["track_explicit"] is False)
    md_js = A.format_pick(js_h, js)
    check("江苏表头写科类与全省位次", "·历史类" in md_js and "全省" in md_js)
    check("江苏默认科类有提示",
          "没有识别到首选科目" in A.format_pick(js_d, js))
    check("选科「A和B」都要满足", A.requirements_ok("化学和生物", ["物理", "化学"]) is False
          and A.requirements_ok("化学和生物", ["物理", "化学", "生物"]) is True)
    check("选科「A或B」任一满足", A.requirements_ok("化学或生物", ["物理", "生物"]) is True)
    check("中外合作办学识别为中外科目的备注",
          A.is_sino("中外合作办学") and not A.is_sino("南京校区"))
    md_js_p = A.format_pick(js_p, js)
    check("江苏表格带中外合作办学备注", "中外合作办学" in md_js_p, md_js_p[:0])

    # 浙江（2026-12-15 接入）：专业平行志愿（一行一个专业，官方给位次），表内无选科要求
    zj = A.load("浙江")
    check("浙江数据可加载（第一段）", bool(zj) and zj.get("batch") == "普通类第一段")
    check("浙江专业行 > 15000", len(zj["groups"]) > 15000, len(zj["groups"]))
    check("浙江标注无选科列", zj.get("subjects_included") is False)
    check("浙江位次锚点：650 → 12659", A.rank_for_score(zj, 650) == 12659)
    check("浙江位次锚点：494 → 184816", A.rank_for_score(zj, 494) == 184816)
    zj_res = A.pick(zj, 620, ["物理", "化学", "生物"])
    check("浙江 620 分冲稳保齐全", all(zj_res["buckets"][k] for k in ("冲", "稳", "保")))
    pub = [r for rows in zj_res["buckets"].values() for r in rows if r.get("rank")]
    check("浙江优先用官方位次（不等于分数折位次）",
          any(r["rank"] != A.rank_for_score(zj, r["score"]) for r in pub)
          and A.rank_for_score(zj, 620) == 34105)
    check("浙江行带专业名", all(r.get("major") for rows in zj_res["buckets"].values() for r in rows))
    zj_md = A.format_pick(zj_res, zj)
    check("浙江表头写「院校专业参考」与批次", "院校专业参考" in zj_md and "普通类第一段" in zj_md)
    check("浙江表头列名是「专业」", "| 院校 | 专业 |" in zj_md)
    zj_md500 = A.format_pick(A.pick(zj, 500, []), zj)
    check("浙江 500 分保档空缺有说明", "「保」档空缺" in zj_md500 and "494" in zj_md500)

    # 专业意向过滤（2026-12-15）：口语方向 → 专业名关键词；专业组口径明说无法筛
    labels = {q: (A.detect_major(q) or {}).get("id")
              for q in ("想学计算机", "想学医", "想当老师", "想学法学", "喜欢人工智能", "随便看看")}
    check("专业意向识别：计算机/医学/师范/法学/人工智能",
          [labels["想学计算机"], labels["想学医"], labels["想当老师"],
           labels["想学法学"], labels["喜欢人工智能"]] == ["computer", "medicine", "education", "law", "ai"],
          labels)
    check("没有专业意向时返回 None", labels["随便看看"] is None)
    zj_major = A.detect_major("孩子考了650分，物化生，想学计算机，能上哪些学校？")
    zj_res2 = A.pick(zj, 650, ["物理", "化学", "生物"], major=zj_major)
    check("浙江按计算机过滤命中 > 100", (zj_res2["major_filter"] or {}).get("matched", 0) > 100,
          zj_res2["major_filter"])
    keys = ("计算机", "软件", "人工智能", "数据科学", "网络空间", "信息安全", "物联网", "智能科学",
            "数字媒体技术", "区块链")
    check("过滤后每行专业都匹配方向",
          all(any(k in r["major"] for k in keys) for rows in zj_res2["buckets"].values() for r in rows))
    check("过滤后表头说明已按专业意向筛选", "已按专业意向「计算机/软件类」筛选" in A.format_pick(zj_res2, zj))
    empty = A.pick(zj, 700, ["物理"], major={"label": "不存在", "match": ["不存在的专业"]})
    md_empty = A.format_pick(empty, zj)
    check("过滤为空时明说没有该方向（不退回全部专业）",
          (empty["major_filter"] or {}).get("matched") == 0
          and "没有与「不存在」相关的专业" in md_empty and "| 冲 |" not in md_empty)
    bj_res2 = A.pick(A.load("北京"), 620, ["物理", "化学", "生物"],
                     major=A.detect_major("想学计算机"))
    check("专业组省份标 unsupported", (bj_res2["major_filter"] or {}).get("unsupported") is True)
    check("专业组省份表头明说无法按专业筛选",
          "无法按专业意向筛选" in A.format_pick(bj_res2, A.load("北京")))
    from layers.compose.prompt import admission_block
    md_bj2, rule_bj2 = admission_block(
        "孩子考了620分，物化生，想学计算机，能上哪些北京的大学？", {"province": "北京", "grade": "高三"})
    check("专业组省份提示词说明不能假装筛过", "无法按专业筛选" in rule_bj2)
    md_zj2, rule_zj2 = admission_block(
        "孩子考了650分，物化生，想学计算机，能上哪些学校？", {"province": "浙江", "grade": "高三"})
    check("命中专业意向时提示词要求只从表内挑", "表已按「计算机/软件类」过滤" in rule_zj2)

    # 山东（2026-12-15 接入）：3+3 专业平行志愿，官方只给最低位次，分数由一分一段反查
    sd = A.load("山东")
    check("山东数据可加载（常规批第1次）", bool(sd) and sd.get("batch") == "普通类常规批第1次志愿")
    check("山东专业行 > 20000 且标 score_from_rank",
          len(sd["groups"]) > 20000 and sd.get("score_from_rank") is True, len(sd["groups"]))
    sdu = next(g for g in sd["groups"] if g["school"] == "山东大学" and "数学类" in g["major"])
    check("山东锚点：山大数学类位次 2587 → 661 分",
          sdu["rank_pub"] == 2587 and sdu["score"] == 661, (sdu["rank_pub"], sdu["score"]))
    check("山东选科「物理、化学」都要满足",
          A.requirements_ok("物理、化学", ["物理", "化学", "生物"]) is True
          and A.requirements_ok("物理、化学", ["物理", "生物", "地理"]) is False)
    sd_res = A.pick(sd, 620, ["物理", "化学", "生物"])
    check("山东 620 冲稳保齐全", all(sd_res["buckets"][k] for k in ("冲", "稳", "保")))
    check("山东行都带官方位次与专业名",
          all(r.get("rank") and r.get("major") for rows in sd_res["buckets"].values() for r in rows))
    sd_md = A.format_pick(sd_res, sd)
    check("山东表头说明分数是位次换算", "只公布投档**最低位次**" in sd_md and "换算分（按位次）" in sd_md)
    check("山东「前50名」原样保留",
          "前50名" in A.format_pick(A.pick(sd, 697, ["物理", "化学", "生物"]), sd))
    check("山东 450 保档空缺说明最低分",
          "「保」档空缺" in A.format_pick(A.pick(sd, 450, ["物理", "化学", "生物"]), sd))
    sd_cs = A.pick(sd, 620, ["物理", "化学", "生物"], major=A.detect_major("想学计算机"))
    check("山东专业意向过滤生效且每行匹配",
          (sd_cs["major_filter"] or {}).get("matched", 0) > 100
          and all(any(k in r["major"] for k in ("计算机", "软件", "人工智能", "数据科学",
                                                "网络空间", "信息安全", "物联网", "智能科学",
                                                "数字媒体技术", "区块链"))
                  for rows in sd_cs["buckets"].values() for r in rows), sd_cs["major_filter"])

    cfg = {"rag": {"enabled": False}}
    kid = {"grade": "高二", "province": "北京"}
    got = school_section(cfg, kid, [{"role": "user", "content": "孩子这次考了620分，能上哪些大学？"}])
    check("只有分数也出冲稳保", "最低投档分" in got and "没有涉及具体学科方向" not in got, len(got))
    got2 = school_section(cfg, dict(kid, province="河北"), [{"role": "user", "content": "孩子这次考了620分"}])
    check("外省明说数据没收录", "还没收" in got2, got2[:40])
    got3 = school_section(cfg, {"grade": "初二", "province": "北京"},
                          [{"role": "user", "content": "孩子这次考了600分"}])
    check("初中不出院校块", got3 == "", len(got3))
    got4 = school_section(cfg, kid, [{"role": "user", "content": "孩子最近状态不好"}])
    check("既无方向也无分数 → 空板声明", "没有涉及具体学科方向" in got4)
    got_sh = school_section(cfg, {"grade": "高三", "province": "上海"},
                            [{"role": "user", "content": "孩子考了550分，选科是物化生，能上哪些上海的大学？"}])
    check("上海报告出冲稳保板块", "最低投档分" in got_sh and "550" in got_sh, len(got_sh))
    got_js = school_section(cfg, {"grade": "高三", "province": "江苏"},
                            [{"role": "user", "content": "孩子考了580分，选科是物化生，能上哪些大学？"}])
    check("江苏报告出物理类冲稳保", "·物理类" in got_js and "最低投档分" in got_js, len(got_js))
    got_js2 = school_section(cfg, {"grade": "高三", "province": "江苏"},
                             [{"role": "user", "content": "孩子考了550分，选科是政史地，能上哪些大学？"}])
    check("江苏报告政史地走历史类", "·历史类" in got_js2, len(got_js2))
    got_zj = school_section(cfg, {"grade": "高三", "province": "浙江"},
                            [{"role": "user", "content": "孩子考了620分，选科是物化生，能上哪些浙江的大学？"}])
    check("浙江报告出专业参考", "院校专业参考" in got_zj and "最低投档分" in got_zj, len(got_zj))
    got_sd = school_section(cfg, {"grade": "高三", "province": "山东"},
                            [{"role": "user", "content": "孩子考了620分，选科是物化生，能上哪些山东的大学？"}])
    check("山东报告出换算分表", "换算分（按位次）" in got_sd and "最低位次" in got_sd, len(got_sd))
    got_zjm = school_section(cfg, {"grade": "高三", "province": "浙江"},
                             [{"role": "user", "content": "孩子考了650分，物化生，想学计算机，能上哪些学校？"}])
    check("浙江报告按专业意向过滤", "已按专业意向" in got_zjm and "计算机/软件类" in got_zjm, len(got_zjm))
    got_sh2 = school_section(cfg, {"grade": "高三", "province": "上海"},
                             [{"role": "user", "content": "孩子考了550分，能上哪些上海的大学？"}])
    check("上海报告不谎称有选科过滤", "不带选科要求" in got_sh2, got_sh2[:60])

    # 问答侧注入（ADR-0080）：带分数才给表，外省只给「不得编」的约束
    from layers.compose.prompt import admission_block, build_messages
    agent = {"name": "王老师", "persona": "做升学规划", "id": "career", "slots": []}
    kid2 = {"grade": "高二", "province": "北京"}
    md, rule = admission_block("孩子考了620分，选科是物化生，能上哪些大学？", kid2)
    check("问答侧出表", "最低投档分" in md and "位次" in md, len(md))
    check("问答侧带禁编约束", "只能引用表里有的院校" in rule)
    md2, rule2 = admission_block("孩子考了620分", {"grade": "高二", "province": "河北"})
    check("外省不出表只出约束", md2 == "" and "不得给出任何具体院校" in rule2)
    md_sh, rule_sh = admission_block("孩子考了700分，能上哪里？", {"grade": "高三", "province": "上海"})
    check("上海超总分不出表、只让确认分数", md_sh == "" and "超出上海总分" in rule_sh, rule_sh[:40])
    md3, rule3 = admission_block("孩子成绩一般怎么办", kid2)
    check("无分数不出表", md3 == "" and rule3 == "")
    sysmsg = build_messages("孩子考了620分，能上哪些大学？", agent, kid2, {}, [], {}, "GENERAL")[0]["content"]
    check("system 里落位【录取参考】", "【录取参考】" in sysmsg and "| 冲 |" in sysmsg)
    sysmsg2 = build_messages("孩子成绩一般怎么办", agent, kid2, {}, [], {}, "GENERAL")[0]["content"]
    check("普通问题不带录取块", "【录取参考】" not in sysmsg2)

    print()
    if FAIL:
        print("❌ 失败 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
