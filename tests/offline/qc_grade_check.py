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
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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

    print("== 本会话年级口径（ADR-0046）==")
    KID = {"grade": "高二"}
    check("选过按我说的 → 有口径", slots_mod.session_grade({"grade": "五年级", "_conflict": "grade"}, KID), "五年级")
    check("选过按档案 → 无口径", slots_mod.session_grade({"grade": "五年级", "_conflict": "profile"}, KID), "")
    check("与档案同值 → 不算口径", slots_mod.session_grade({"grade": "高二", "_conflict": "grade"}, KID), "")
    check("没裁决过 → 无口径", slots_mod.session_grade({}, KID), "")

    # 已确认口径后：这轮没提年级 → 沿用；又提同一个年级 → 不算新冲突
    check("沿用口径（本轮没提年级）",
          slots_mod.slot_from_question(SLOT, "英语一直掉队，怎么提", KID, CFG, decided="五年级"),
          ("五年级", "decided"))
    check("重提同一口径 → 不再算冲突",
          slots_mod.slot_from_question(SLOT, "孩子现在五年级，英语一直掉队", KID, CFG, decided="五年级"),
          ("五年级", "input_grade_same"))
    s_dec, _m, _t, ctx_dec = slots_mod.judge_slots({"slots": []}, "英语一直掉队，怎么提", KID, CFG, decided="五年级")
    check("judge 沿用口径进 slots", {k: v for k, v in s_dec.items() if k == "grade"}, {"grade": "五年级（家长本次说明）"})
    check("judge 沿用口径不进 ctx（没有新冲突）", ctx_dec, {})
    s_plain, _m2, _t2, _c2 = slots_mod.judge_slots({"slots": []}, "英语一直掉队，怎么提", KID, CFG)
    check("没口径时仍用档案", {k: v for k, v in s_plain.items() if k == "grade"}, {"grade": "高二"})

    # 同一口径不重复问；出现新年级才再问，且措辞带上前面确认过的口径
    check("同一口径不重复问",
          slots_mod.ask_conflict("孩子现在五年级，英语一直掉队", KID, (), decided="五年级"), [])
    ask_new = slots_mod.ask_conflict("孩子现在初一，数学怎么补", KID, (), decided="五年级")
    check("新年级 → 再问一次", len(ask_new), 1)
    check("再问措辞带已确认口径",
          ("本会话前面确认按「五年级」算" in ask_new[0]["label"]) if ask_new else False, True)
    # 2026-12-03：选项去重（原来「还不确定」重复一条、「举例/别家孩子」多余），且首问措辞先给档案
    _opts = ask_new[0]["options"] if ask_new else []
    check("选项不重复", len(_opts), len(set(_opts)))
    check("年级冲突不再列「举例/别家孩子」",
          any("举例" in o or "别人家" in o for o in _opts), False)
    ask_first = slots_mod.ask_conflict("孩子现在五年级，英语一直掉队", KID, ())
    check("首问措辞带上档案年级",
          ("高二" in ask_first[0]["label"]) if ask_first else False, True)
    # 「档案记的是」必须是档案里的真实年级，与口径同学段时也不能把口径值写成档案值
    check("措辞里的档案值是真实档案年级",
          ("档案记的是「高二」" in ask_new[0]["label"]) if ask_new else False, True)
    check("「按照档案」选项带真实档案年级",
          any(o.startswith("按照档案（高二") for o in _opts), True)

    # 五个选项各自落点
    def apply(ans):
        sl, cx, tr = {}, {}, []
        slots_mod._apply_conflict("grade", ans, "孩子现在五年级，英语一直掉队", KID, sl, cx, tr, decided="五年级")
        return sl.get("grade"), cx.get("_conflict"), cx.get("grade")
    check("就按这个年级看 → 只换年级口径",
          apply("按我刚说的（五年级，这次就按这个年级看）"), ("五年级（家长本次说明）", "grade", "五年级"))
    check("举例/别人家孩子 → 整档案屏蔽",
          apply("按我刚说的（五年级，我是在举例或说别人家的孩子）"), ("五年级（本会话）", "mine", "五年级"))
    check("按档案 → 撤销会话口径",
          apply("按照档案（高二，我问题里面的信息写错了）"), ("高二（以档案为准）", "profile", None))
    check("还不确定 → 口径未确认",
          apply("还不确定"), ("五年级（本会话，口径未确认）", "unsure", "五年级"))
    check("两种都给 → 双口径",
          apply("两种都给出答案"), ("五年级（本次）/ 高二（档案）", "both", None))

    # 只提另一个学段、没点年级（ADR-0046 扩展）：按冲突破例问一次，确认后整场沿用
    STAGE = [("小学阶段怎么培养阅读习惯", "小学"), ("初中数学怎么学", "初中"),
             ("幼儿园阶段怎么启蒙", "幼儿园"), ("高中阶段怎么规划选科", ""),
             ("小学和初中阶段怎么规划", ""), ("想考好大学，初中要打好什么基础", ""),
             ("小学三、四、五、六年级，孩子的语文学习怎么规划", ""), ("三、四年级怎么规划", "")]
    for q, want_stage in STAGE:
        check("学段「%s」→ %s" % (q[:14], want_stage or "不问"), child_mod.stage_conflict(q, "高二"), want_stage)
    _st, _m, _t, _c = slots_mod.judge_slots({"slots": []}, "小学阶段怎么培养阅读习惯", KID, CFG)
    check("学段冲突挂起等家长裁决", _c.get("_grade_hold"), "小学")
    check("学段冲突这几轮仍按档案口径",
          slots_mod.slot_from_question(SLOT, "小学阶段怎么培养阅读习惯", KID, CFG), ("小学", "input_grade"))

    # 口径定成小学后再问初中：以「已确认口径」为基准再问一次，不是拿档案去比（ADR-0046）
    _k2 = dict(KID, grade="高二")
    for q in ("初中呢", "那初中阶段呢，怎么规划", "初中数学怎么学"):
        check("口径小学后问「%s」→ 再问一次" % q[:8],
              [u["value"] for u in child_mod.detect_updates(q, _k2, "小学")], ["初中"])
    # 同属小学段的三年级不算新冲突：判重按学段（norm_grade），细节年级交给提示词
    _u = child_mod.detect_updates("小学三年级数学怎么补", _k2, "小学")
    check("同属小学段的三年级不算换学段（口径仍是小学，不改判）",
          child_mod._span_key(child_mod._grade_span(
              slots_mod.clean_conflict_value(_u[0]["value"]))) == "小学", True)
    check("口径小学后再问「孩子现在初三」→ 换成初中，再问一次",
          child_mod._span_key(child_mod._grade_span(
              slots_mod.clean_conflict_value(
                  child_mod.detect_updates("孩子现在初三，中考怎么准备", _k2, "小学")[0]["value"]))),
          "初中")

    # 非年级字段不出现「这次就按这个年级看」这句错位文案
    dist = slots_mod.ask_conflict("我家在北京市海淀区，怎么选学校", {"grade": "高二", "district": "朝阳区"})
    check("区县冲突没有年级选项",
          any("这个年级看" in o for f in dist for o in f["options"]), False)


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
