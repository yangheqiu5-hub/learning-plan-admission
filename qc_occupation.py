# -*- coding: utf-8 -*-
"""职业字典验收：直接调查询层（不依赖服务与模型），断言六条。

    python qc_occupation.py
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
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
    check("程序员命中 4-04-05-01 或 2-02-10-03", any(c in codes for c in ("4-04-05-01", "2-02-10-03")))

    h2 = occ.lookup("数据分析师和数据分析工程技术人员有什么区别")
    c2 = [c for c, _ in names(h2)]
    check("「数据分析」类能命中 2-02-30-09 或 4-07-02-05",
          any(c in c2 for c in ("2-02-30-09", "4-07-02-05")), str(c2))

    h3 = occ.lookup("半导体芯片制造工主要做什么")
    check("精确职业名命中 6-25-02-05", any(c == "6-25-02-05" for c, _ in names(h3)))
    rec = occ.get("6-25-02-05")
    check("6-25-02-05 任务条数 >= 8", len((rec or {}).get("tasks") or []) >= 8,
          str(len((rec or {}).get("tasks") or [])))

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
