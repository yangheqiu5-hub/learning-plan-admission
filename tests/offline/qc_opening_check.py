"""首句句式模板与尾章格式的离线验收（ADR-0076）。

为什么要离线钉住：
1. 「一句话答案」的句式模板是新判据（模型行为不确定，定律五），必须能一键回旧
   口径（intent.opening_gate=false）并每次改提示词都跑一遍；
2. 尾章格式（二级标题 vs 加粗）在真实回答里会漂，G-12 原来只认 `##`、把加粗
   尾章报成「缺失」——这里用合成答案把「## 通过、** 触发未用二级标题」钉死。

用法：.venv\\Scripts\\python.exe qc_opening_check.py   （离线，无参数）
"""

import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

FAIL = []


def check(title, ok, detail=""):
    print(("  ✅ " if ok else "  ❌ ") + title + ("" if ok else "：" + str(detail)[:200]))
    if not ok:
        FAIL.append(title)


def load_cfg():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for name in ("config.json", "config.example.json"):
        p = os.path.join(root, name)
        if os.path.exists(p):
            return json.load(open(p, encoding="utf-8")), name
    return {}, ""


def main():
    from layers.intake import intent as I

    cfg, src = load_cfg()
    intent_cfg = (cfg.get("intent") or {})
    types = {t.get("id"): t for t in (intent_cfg.get("types") or [])}

    print("")
    print("一、句式模板是否进提示词（config: %s）" % (src or "未找到"))
    print("")
    I.set_opening_gate(cfg)
    for tid in ("L1", "L2", "L4"):
        block = I.intent_block(types.get(tid) or {"id": tid, "name": tid})
        check("%s 有 opening 字段" % tid, bool((types.get(tid) or {}).get("opening")))
        check("%s 提示词渲染首句句式" % tid, "首句句式（ADR-0076" in block)
    for tid in ("L3", "L5"):
        block = I.intent_block(types.get(tid) or {"id": tid, "name": tid})
        check("%s 不套首句模板（本批不改）" % tid, "首句句式（ADR-0076" not in block)
    check("L4 首句上限 40 字（含分档，与 2.3 参考版同量级）",
          int((types.get("L4") or {}).get("opening_max") or 0) == 40)

    print("")
    print("二、opening_gate 回退开关")
    print("")
    I.set_opening_gate({"intent": {"opening_gate": False}})
    off = I.intent_block(types.get("L1") or {"id": "L1", "name": "L1"})
    check("opening_gate=false 时 L1 不再渲染模板", "首句句式（ADR-0076" not in off)
    I.set_opening_gate(cfg)
    check("opening_gate 缺省=开", I.opening_enabled() is True)

    print("")
    print("三、首句硬线（合成答案，复用 intent.opening_verdict）")
    print("")
    check("好答案：先判定后理由，≤30 字",
          I.opening_verdict("不成立。分数高不等于能报，选科不符直接失去报考资格。")["issues"] == [])
    check("好答案：决策类先给结论",
          I.opening_verdict("建议直接选物理和化学，第三门按方向定。")["issues"] == [])
    check("坏答案：骑墙开头被拒",
          "骑墙/过渡开头" in I.opening_verdict("取决于孩子的情况，各有千秋。")["issues"])
    check("坏答案：超 30 字被拒",
          any("字>" in x for x in
              I.opening_verdict("从全国多数地区看" + "很长的背景说明" * 6 + "。")["issues"]))

    print("")
    print("四、尾章格式（## 通过；** 报未用二级标题）")
    print("")
    t = {"action": False}
    md = ("不成立。分数只是入场券。\n\n## 给您的提醒\n以当年目录为准。\n\n"
          "## 下一步可以问\n「A？」\n「B？」\n「C？」")
    v_md = I.tail_verdict(md, t)
    check("## 尾章：尾章齐全", v_md["missing"] == [], v_md)
    check("## 尾章：推荐问题 3/3", v_md["nq"] == 3, v_md)
    bold = ("不成立。分数只是入场券。\n\n**给您的提醒**\n以当年目录为准。\n\n"
            "**下一步可以问**\n「A？」\n「B？」\n「C？」")
    v_b = I.tail_verdict(bold, t)
    check("** 尾章：报「未用二级标题」", v_b["bold"] != [], v_b)
    check("** 尾章：verdict 含未用二级标题", "未用二级标题" in v_b["verdict"], v_b)

    print("")
    if FAIL:
        print("❌ 失败 %d 项：" % len(FAIL))
        for x in FAIL:
            print("   - " + x)
        sys.exit(1)
    print("✅ 全部通过")


if __name__ == "__main__":
    main()
