# -*- coding: utf-8 -*-
"""政策题分层判据断言（ADR-0073 补四收口，2026-12-10）。

用法：.venv\\Scripts\\python.exe qc_policy_need_check.py
前置：无（纯函数，evidence 传空表）。

背景：用户口径「教养/方法类交模型通识，只有需要官方知识/政策才联网」。
旧判据 _POLICY_TOPICS 全词单命中——「选科时特别纠结怎么办」含「选科」就被
判政策题（定律二：字面量）。新判据分两档：强词单命中；话题词需与政策对象词
共现。回退开关 web_search.policy_topic_gate=false 恢复旧口径。
"""
import sys

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

import server  # noqa: E402
from core import websearch  # noqa: E402

FAIL = []


def case(name, ok, detail=""):
    print("%s %s%s" % ("✅" if ok else "❌", name, ("｜" + str(detail)) if detail else ""))
    if not ok:
        FAIL.append(name)


# ① 2.4 教养/自我认知四题：新口径必须判非政策（本次收口目标）
N = {
    "选科时特别纠结怎么办？": False,
    "怎么判定一门科目是不是自己的优势学科？": False,
    "自律性偏弱的孩子，选科优先选冷门组合还是大众组合": False,
    "选科要优先看成绩、兴趣还是未来报考专业？": False,
}
# ② ADR-0073 实测基准：新口径不得翻
N.update({
    "空调加氟一般多少钱": False,
    "孩子自制力差，可以选走班模式吗": False,
    "2028年内蒙古高考选科政策有什么变化": True,
    "河北采用哪一种选科模式": True,
    "北京和河北哪个 3+3": True,          # 省份锚点
})
# ③ 2.3 政策题：不得被收紧误伤
N.update({
    "高考分数高就能报考目标专业吗？": True,   # 高考+能报
    "新高考赋分是怎么算的": True,             # 强词
    "2027年选考科目要求有什么变化": True,     # 选考+要求
})
for q, exp in N.items():
    got = server._policy_need(q, [])
    case("%s → %s" % (q[:22], "政策" if exp else "非政策"), got == exp,
         "实际=%s" % ("政策" if got else "非政策"))

# ④ 词表完整性：强词+话题词 = 原 _POLICY_TOPICS 全集（定律一：不丢词）
strong = set(websearch._POLICY_TOPIC_STRONG)
soft = set(websearch._POLICY_TOPIC_SOFT)
orig = set(websearch._POLICY_TOPICS) | {"报考"}
case("分层词表并集覆盖原表+报考", (strong | soft) == orig,
     "缺=%s 多=%s" % (orig - (strong | soft), (strong | soft) - orig))
case("强词/话题词无交集", not (strong & soft))

# ⑤ 回退开关：gate=false 恢复 ADR-0073 旧口径（全词单命中）
cfg_old = {"web_search": {"policy_topic_gate": False}}
case("回退口径：纠结题判政策（旧行为）",
     server._policy_need("选科时特别纠结怎么办？", [], cfg_old) is True)
case("回退口径：内蒙古政策题仍政策",
     server._policy_need("2028年内蒙古高考选科政策有什么变化", [], cfg_old) is True)

print()
if FAIL:
    print("❌ 未过：%s" % FAIL)
    sys.exit(1)
print("✅ 政策题分层判据全部通过")
