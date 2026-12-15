# -*- coding: utf-8 -*-
"""职业字典验收：直接调查询层（不依赖服务与模型），断言六条。

    python qc_occupation.py
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from layers import occupation as occ

FAIL = []


def check(name, cond, detail=""):
    print(("  ✅ " if cond else "  ❌ ") + name + (("：" + detail) if detail else ""))
    if not cond:
        FAIL.append(name)


def names(hits):
    return [(h["rec"]["code"], h["rec"]["name"]) for h in hits]


def main():
    st = occ.status()
    print("字典：%d 职业 / %d 别名 / %d 集群 / %d 映射" % (
        st["jobs"], st["aliases"], st["clusters"], st["majors"]))
    check("字典非空且无错误", st["jobs"] == 1636 and not st["error"], st.get("error") or "")

    h = occ.lookup("程序员是干什么的")
    codes = [c for c, _ in names(h)]
    check("口语「程序员」能落到正式职业", bool(codes), str(codes))
    # 以前这条写的是 `any(c in ("4-04-05-01", "2-02-10-03"))`，两个都算过，
    # 所以「答案主体被 core 抢走」这个缺陷一条断言也没红过。现在锁死第一位。
    check("「程序员」首位 = 4-04-05-01 计算机程序设计员（与写代码的大典定义一致）",
          codes[:1] == ["4-04-05-01"], str(names(h)[:2]))
    check("「程序员」第二位 = 2-02-10-03 计算机软件工程技术人员（同一叫法的备选）",
          codes[1:2] == ["2-02-10-03"], str(names(h)[:2]))

    # 分层不得抢过匹配级别：这三条曾经全部靠 layer 排序排错
    for q, want in (("电工", "6-31-01-03"), ("焊工", "6-18-02-04"), ("医生", "2-05-01-01")):
        got = [c for c, _ in names(occ.lookup(q))]
        check("「%s」首位 = %s（精确/别名命中不被 core 弱命中压掉）" % (q, want),
              got[:1] == [want], str(got[:3]))

    # 回答里印了编码，家长拿编码回查必须能落地（以前完全 no hit）
    c_self = [c for c, _ in names(occ.lookup("4-04-05-01"))]
    check("编码可查：4-04-05-01 首位命中自己", c_self[:1] == ["4-04-05-01"], str(c_self[:3]))
    c_xiao = [c for c, _ in names(occ.lookup("4-04-05", limit=12))]
    check("编码前缀可查：4-04-05 列出该小类 11 个职业且按编码序",
          len(c_xiao) == 11 and c_xiao == sorted(c_xiao), "%d 条" % len(c_xiao))

    # 排序单调性：任一字词，输出序列的匹配级别必须非降（能抳住未来任何层级逆序回归）
    WORDS = ["程序员", "电工", "焊工", "医生", "护士", "老师", "会计", "律师", "司机",
             "数据分析师", "产品经理", "算法工程师", "测试工程师", "运维工程师", "网络工程师",
             "前端开发", "后端开发", "人工智能工程师", "电商运营", "新媒体运营", "平面设计师",
             "芯片工程师", "集成电路", "半导体芯片制造工", "外延工", "焊工这个职业",
             "数据分析师和数据分析工程技术人员有什么区别"]
    bad = []
    for w in WORDS:
        lv = [x["level"] for x in occ.lookup(w, limit=8)]
        if lv != sorted(lv):
            bad.append("%s%s" % (w, lv))
    check("排序单调性：%d 个口语词的匹配级别不逆序" % len(WORDS), not bad, "；".join(bad[:3]))

    # 市场叫法覆盖：这些词大典里有对应职业，只是名字不一样；一旦漏掉就会掉进
    # 「无大典证据 → 模型凭记忆补」的老路（程序员那种错就是这么来的）
    MARKET = {
        "厨师": "4-03-02-01", "汽修工": "4-12-01-01", "外卖骑手": "4-10-08-01",
        "社工": "2-07-10-01", "项目经理": "2-02-30-04", "hr": "2-06-08-01",
        "人事": "2-06-08-01", "出纳": "2-06-03-00", "法务": "2-07-08-00",
        "同传": "2-10-05-01", "全栈工程师": "2-02-10-03",
        "室内设计师": "4-08-08-07", "数控操作工": "6-18-01-07",
    }
    gone = [w for w, c in MARKET.items() if not ([x for x, _ in names(occ.lookup(w))][:1] == [c])]
    check("市场叫法 %d 词都能落到对应职业" % len(MARKET), not gone,
          "；".join("%s→%s" % (w, MARKET[w]) for w in gone[:4]))

    # 相近职业候选集：由代码给，同叫法备选 + 同小类兄弟都得在
    rel = occ.related_evidence("4-04-05-01")
    check("相近职业候选集含同叫法备选 2-02-10-03", bool(rel) and "2-02-10-03" in rel["content"])
    check("相近职业候选集含同小类 4-04-05 全部 10 个兄弟",
          bool(rel) and all(("4-04-05-%02d" % i) in rel["content"] for i in range(2, 12)))

    h2 = occ.lookup("数据分析师和数据分析工程技术人员有什么区别")
    c2 = [c for c, _ in names(h2)]
    check("「数据分析」类能命中 2-02-30-09 或 4-07-02-05",
          any(c in c2 for c in ("2-02-30-09", "4-07-02-05")), str(c2))

    h3 = occ.lookup("半导体芯片制造工主要做什么")
    check("精确职业名命中 6-25-02-05", any(c == "6-25-02-05" for c, _ in names(h3)))
    rec = occ.get("6-25-02-05")
    check("6-25-02-05 任务条数 >= 8", len((rec or {}).get("tasks") or []) >= 8,
          str(len((rec or {}).get("tasks") or [])))

    # 任务全量给：fmt_content 以前只给前 8 条，厨师（11 条）被砍成 8 条，
    # 模型再砍到 5 条还写「照抄大典原文」。这里锁死「一条不少」+ 条数自报。
    cook = occ.get("4-03-02-01")
    ctasks = (cook or {}).get("tasks") or []
    body = occ.fmt_content(cook)
    check("fmt_content 自报总条数（厨师共 %d 条）" % len(ctasks),
          ("共 %d 条" % len(ctasks)) in body, body[:60])
    missing = [t for t in ctasks if t not in body]
    check("fmt_content 不漏任务（厨师 %d 条全在）" % len(ctasks), not missing,
          "；".join(missing[:2])[:100])
    allrec = occ.load()["by_code"].values()
    longest = max(allrec, key=lambda r: len(r.get("tasks") or []))
    lbody = occ.fmt_content(longest)
    check("最长任务表也不截断（%s 共 %d 条）" % (longest["code"], len(longest["tasks"])),
          all(t in lbody for t in longest["tasks"]))

    ch = occ.selection_chain("2-02-38-09")
    check("集成电路工程技术人员能反推专业类", ch.get("ok") and ch.get("majors"), str(ch.get("majors")))
    check("反推选科含物理与化学", "物理" in (ch.get("selection") or "") and "化学" in (ch.get("selection") or ""),
          ch.get("selection"))

    h4 = occ.lookup("火星探测器维修师是干什么的")
    check("不存在的职业不瞎匹配（或明确给最接近分类）",
          all(k not in [c for c, _ in names(h4)] for k in ("火星探测器维修师",)), str(names(h4))[:80])

    ch2 = occ.selection_chain("8-00-00-00")
    check("未映射职业返回 ok=false（调用方必须说不许猜）", not ch2.get("ok"), ch2.get("reason"))

    cards = occ.cards("info_digital", 200)
    check("信息与数字集群有卡且含 core", bool(cards) and any(c["layer"] == "core" for c in cards),
          "%d 张" % len(cards))
    check("卡片默认不含 special", all(c["layer"] != "special" for c in cards))

    print("")
    if FAIL:
        print("未通过 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
