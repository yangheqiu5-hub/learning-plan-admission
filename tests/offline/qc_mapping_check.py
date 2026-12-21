# -*- coding: utf-8 -*-
"""qc_mapping_check.py —— 职业/专业/院校映射的离线自检（P2-22，ADR-0078/0079）。

测什么：
    14 组职业方向集群全覆盖（每组 name/note/zhong 非空、无重复归属）；
    ADR-0078 的 2-01 科学研究人员按小类拆分（生物学→自然科学、历史学→人文与法律等）；
    uni_map 92 条「专业类→一级学科」结构与非空、已知映射；
    空卡不编（无映射不硬造）、manufacture 整组 special 回退；
    家长口语→专业意向识别（detect_major）。

用法：
    python .venv/Scripts/python.exe tests/offline/qc_mapping_check.py
前置：data/occupation/ 与 data/uni_map.json 在仓库（本 worktree 已有）。
口径：任何一条 ❌ 都 exit 1。
"""
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from layers import occupation as O          # noqa: E402
from layers import admission as AD          # noqa: E402
from layers.compose import report as R      # noqa: E402

FAIL = 0
WANT_CLUSTERS = {
    "natural_sci": "自然科学", "math_eng": "数理与工程", "info_digital": "信息与数字",
    "life_health": "生命与健康", "humanities_law": "人文与法律", "econ_finance": "经管与金融",
    "edu_psych": "教育与心理", "art_design": "艺术与设计", "media_culture": "传媒与文化",
    "agri_env": "农林与环境", "manufacture": "制造与技能", "transport_build": "交通与建筑",
    "public_service": "公共事务", "logistics": "物流与生活服务",
}


def check(name, cond, detail=""):
    global FAIL
    if cond:
        print("  ✅ %s" % name)
    else:
        FAIL += 1
        print("  ❌ %s%s" % (name, ("：" + str(detail)) if detail else ""))


def main():
    print("[1] 14 组职业方向集群全覆盖")
    cl = O.clusters()
    check("集群数 = 14", len(cl) == 14, len(cl))
    check("14 个 id/name 与口径一致",
          {k: (v or {}).get("name") for k, v in cl.items()} == WANT_CLUSTERS,
          {k: (v or {}).get("name") for k, v in cl.items()})
    missing_note = [k for k, v in cl.items() if not str((v or {}).get("note") or "").strip()]
    check("每组都有学科门类 note", not missing_note, missing_note)
    missing_zhong = [k for k, v in cl.items() if not (v or {}).get("zhong")]
    check("每组都有中类/小类归属（zhong 非空）", not missing_zhong, missing_zhong)
    allz = [z for v in cl.values() for z in ((v or {}).get("zhong") or [])]
    dup = sorted({z for z in allz if allz.count(z) > 1})
    check("中类/小类无重复归属", not dup, dup)

    print("\n[2] ADR-0078：2-01 科学研究人员按小类拆分")
    z = {k: set((v or {}).get("zhong") or []) for k, v in cl.items()}
    check("生物学研究 2-01-06 归自然科学", "2-01-06" in z.get("natural_sci", set()))
    check("哲学/历史/法学研究归人文与法律",
          {"2-01-01", "2-01-03", "2-01-05", "2-01-10"} <= z.get("humanities_law", set()))
    check("医学研究 2-01-08 归生命与健康", "2-01-08" in z.get("life_health", set()))
    check("农业研究 2-01-07 归农林与环境", "2-01-07" in z.get("agri_env", set()))
    check("数理与工程不含任何 2-01-* 研究类（拆分前整中类塞这里的病根）",
          not any(x.startswith("2-01") for x in z.get("math_eng", set())),
          sorted(x for x in z.get("math_eng", set()) if x.startswith("2-01")))

    print("\n[3] uni_map 92 条「专业类→一级学科」")
    mp, sp, jb = R._uni_tables()
    check("map 条目数 = 92", len(mp) == 92, len(mp))
    bad = [k for k, v in mp.items()
           if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v)]
    check("每条都是字符串列表（允许空列表）", not bad, bad[:5])
    empty = sorted(k for k, v in mp.items() if not v)
    check("5 条显式空卡（公安/军事/医学技术等，不编造）",
          set(empty) == {"公安学类", "生物工程类", "公安技术类", "医学技术类",
                         "军事学相关专业（军队院校招生）"}, empty)
    check("其余 87 条均有非空一级学科", len(mp) - len(empty) == 87, len(mp) - len(empty))
    check("哲学类 → 哲学", mp.get("哲学类") == ["哲学"], mp.get("哲学类"))
    check("计算机类 → 计算机科学与技术/软件工程",
          mp.get("计算机类") == ["计算机科学与技术", "软件工程"], mp.get("计算机类"))
    check("临床医学类 → 临床医学", mp.get("临床医学类") == ["临床医学"], mp.get("临床医学类"))
    check("历史学类 → 中国史/世界史/考古学",
          mp.get("历史学类") == ["中国史", "世界史", "考古学"], mp.get("历史学类"))
    check("生物科学类 → 生物学", mp.get("生物科学类") == ["生物学"], mp.get("生物科学类"))
    check("spoken（家长口语）非空", bool(sp), list(sp)[:5])
    check("jobs（职业名→专业类）非空", bool(jb), list(jb)[:5])

    print("\n[4] 空卡不编 / special 回退")
    check("uni_map 无该专业类时不硬造（get 返回 None）", mp.get("不存在的专业类") is None)
    cards_sp = O.cards("manufacture")
    check("manufacture 整组 special 也有卡（ADR-0078 回退）", bool(cards_sp), len(cards_sp))
    check("manufacture 卡层为 special",
          cards_sp and all(c.get("layer") == "special" for c in cards_sp),
          sorted({c.get("layer") for c in cards_sp}))
    st = O.status()
    check("职业字典状态正常（无 error、jobs=1636）",
          not st.get("error") and st.get("jobs") == 1636, st)

    print("\n[5] 家长口语 → 专业意向识别")
    dm = AD.detect_major("孩子想学计算机")
    check("「想学计算机」识别为计算机类", bool(dm) and "计算机" in (dm.get("match") or []), dm)
    check("无专业意向句返回 None", AD.detect_major("随便聊聊") is None)
    check("major_alias 含 computer 方向", "computer" in AD._major_alias(), list(AD._major_alias())[:5])

    print("")
    if FAIL:
        print("❌ %d 项未过" % FAIL)
        return 1
    print("✅ 职业/专业/院校映射口径全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
