# -*- coding: utf-8 -*-
"""年级槽位回归（ADR-0042）：提问里没明确提出年级时，一律用档案里的年级。

口径（用户 2026-12-01 拍板）：
- 提问**明确提出**自家孩子现在的年级（带「孩子/我家/现在/读/马上」等锚点）→ 认。
- 列举（「小学三、四、五、六年级」）、课本/泛指（「三年级的内容」「初二数学考 70 分」）、
  别人家孩子（「老二五年级」）、以前的情形（「三年级开始学奥数」）→ 不算，回落档案。
- 会话里上一轮残留的年级，追问没重提 → 不算，回落档案。
- 跨学段换年级（档案高二说「孩子现在五年级」）→ 认但挂起，让家长裁决。

用法：
    python qc_grade_check.py             # 跑全部用例
    python qc_grade_check.py --self-test # 与全量相同（保留统一入口）

前置：无网络、无 LLM（模型兜底分支用假函数替身）。
"""
import argparse
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import core.child as child_mod
import layers.intake.slots as slots_mod
from layers.compose.prompt import reconcile_grade

FAIL = []
TOTAL = []
SLOT = {"key": "grade", "label": "孩子现在的年级/学段", "type": "select", "required": True}
CFG = {"routing": {"universal_slots": [SLOT]}}


def check(name, got, want):
    TOTAL.append(name)
    ok = got == want
    print(("  ok  " if ok else "  FAIL") + " %s: %r" % (name, got) + ("" if ok else " (want %r)" % (want,)))
    if not ok:
        FAIL.append(name)


def explicit_cases():
    # (问题, 档案年级, 期望 explicit_grade 返回值)
    return [
        ("小学三、四、五、六年级，孩子的语文学习怎么规划", "高二", None),
        ("三、四年级怎么规划", "三年级", None),
        ("一二年级要不要学奥数", "三年级", None),
        ("三年级的内容孩子都跟不上", "高二", None),
        ("老二五年级，怎么补", "三年级", None),
        ("孩子现在三年级" + "，老二五年级", "高二", "三年级"),  # 带自家锚点的那句认；两个不同年级才调模型
        ("孩子现在三年级，语文怎么学", "三年级", "三年级"),
        ("孩子现在五年级，英语一直掉队", "高二", "conflict:五年级"),
        ("我家娃读初一", "三年级", "conflict:初中一年级"),
        ("初二数学考 70 分怎么提", "高二", "conflict:初中二年级"),
        ("五年级数学怎么补", "", "五年级"),
        ("初二数学考 70 分怎么提", "", "初中二年级"),
    ]


def slot_cases():
    # (问题, 档案年级, 期望 slot_from_question 返回值)
    return [
        ("小学三、四、五、六年级，孩子的语文学习怎么规划", "高二", ("高二", "profile")),
        ("她寒假快到了，出一个寒假语文学习规划时间表", "高二", ("高二", "profile")),
        ("孩子现在三年级，语文怎么学", "三年级", ("三年级", "input")),
        ("孩子现在五年级，英语一直掉队", "高二", ("五年级", "input_grade")),
        ("五年级数学怎么补", "", ("五年级", "input")),
    ]


def judge_cases():
    # (问题, 档案年级, 期望 slots, 期望 ctx 摘要)
    return [
        ("小学三、四、五、六年级，孩子的语文学习怎么规划", "高二", {"grade": "高二"}, {}),
        ("孩子现在三年级，语文怎么学", "三年级", {"grade": "三年级（家长本次说明）"}, {"grade": "三年级"}),
        ("孩子现在五年级，英语一直掉队", "高二", {"grade": "高二（档案）"}, {"_grade_hold": "五年级"}),
    ]


def run():
    print("== explicit_grade ==")
    for q, g, want in explicit_cases():
        check("%s / 档案%s" % (q[:16], g or "空"), child_mod.explicit_grade(q, {"grade": g}), want)

    print("== slot_from_question ==")
    for q, g, want in slot_cases():
        check("%s / 档案%s" % (q[:16], g or "空"), slots_mod.slot_from_question(SLOT, q, {"grade": g}, CFG), want)

    print("== judge_slots ==")
    for q, g, want_s, want_c in judge_cases():
        s, _missing, _trace, ctx = slots_mod.judge_slots({"slots": []}, q, {"grade": g}, CFG)
        check("%s slots" % q[:16], {k: v for k, v in s.items() if k == "grade"}, want_s)
        check("%s ctx" % q[:16], ctx, want_c)

    print("== reconcile_grade ==")
    check("无标记用档案", reconcile_grade({"grade": "三年级"}, {"grade": "三年级"})["grade"], "三年级")
    check("本会话标记被忽略", reconcile_grade({"grade": "三年级"}, {"grade": "六年级（本会话已知）"})["grade"], "三年级")
    check("家长本次说明生效", reconcile_grade({"grade": "三年级"}, {"grade": "五年级（家长本次说明）"})["grade"],
          "五年级（家长本次说明；这次不用档案里的「三年级」）")
    check("档案空时保留原值", reconcile_grade({}, {"grade": "六年级"})["grade"], "六年级")

    print("== 模型兜底 ==")
    calls = []

    def fake_model(question, child, cfg=None, timeout=None):
        calls.append(question)
        return "三年级"

    orig = slots_mod.grade_from_model
    slots_mod.grade_from_model = fake_model
    try:
        TWO = "孩子现在三年级" + "，老二五年级"
        THREE = "老大三年级" + "老二五年级"
        got = slots_mod.slot_from_question(SLOT, TWO, {"grade": "高二"}, CFG)
        check("别人家孩子（老二）→ 用自家那句，不调模型", (got, len(calls)), (("三年级", "input"), 0))
        calls.clear()
        slots_mod.slot_from_question(SLOT, "小学三、四、五、六年级", {"grade": "高二"}, CFG)
        check("列举句 → 不调模型", len(calls), 0)

        def boom(*a, **k):
            raise RuntimeError("模型挂了")
        slots_mod.grade_from_model = boom
        check("模型失败 → 回落档案", slots_mod.slot_from_question(SLOT, THREE, {"grade": "高二"}, CFG),
              ("高二", "profile"))
    finally:
        slots_mod.grade_from_model = orig

    print("== 会话回灌闸门 ==")
    # server.py 里的闸门逻辑：会话里的年级不是原话明确提出就不回灌
    for q, keep in [("她寒假快到了，出一个寒假语文学习规划时间表", False), ("孩子现在五年级，英语一直掉队", True)]:
        gated = bool(child_mod.explicit_grade(q, {"grade": "高二"}))
        check("%s → %s" % (q[:16], "回灌" if keep else "丢弃"), gated, keep)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true", help="与全量相同（统一入口）")
    ap.parse_args()
    run()
    if FAIL:
        print("\n❌ 失败 %d 项：%s" % (len(FAIL), "; ".join(FAIL)))
        return 1
    print("\n✅ 全部通过（%d 项断言）" % len(TOTAL))
    return 0


if __name__ == "__main__":
    sys.exit(main())
