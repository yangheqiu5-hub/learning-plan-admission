#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""路由口径双轨验收（ADR-0051）：模型判领域 vs 词根最长命中。

用法：python qc_route_check.py（离线、无参数；模型用替身，不联网）
前提：仓库根可导入。改的是 imported 模块里的函数引用（layers.dispatch._model_route_ex），
      绝不重写仓库 config.json。

验两件事：
  1. llm 口径的接线是否正确——模型给什么就用什么、名单外 id 要回落、调用失败要回落词根；
  2. 「形态词抢学科」这个病确实治好了——同一句话在 rule 口径下被「时间表」抢给 general，
     在 llm 口径下按学科归 learning。

不验「模型判得准不准」——那是线上实测的事（真实问题集见 ADR-0051 验收一节），
桩只能证明接线对，不能证明模型聪明。这一点必须写清楚，否则绿了会被误读成模型质量合格。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import layers.dispatch as D

FAIL = []
OK = []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print("✅ %s" % name)
    else:
        FAIL.append(name)
        print("❌ %s%s" % (name, ("  " + detail) if detail else ""))


def fake_cfg(mode):
    """最小配置：只给路由需要的两段，不读仓库 config.json（避免真 key / 真 model）。"""
    return {
        "routing": {"mode": mode},
        "llm": {"enabled": False},          # llm_ready 走 false → 不会真发请求
        "intent": {"llm": {"enabled": False}},
    }


def stub_model(agent_id, note=""):
    """替身模型：固定返回一个 agent id（或 None 表示判不出）。"""
    def _fake(question, cfg, agents, rid_hint=""):
        # 现行实现在 route_agent_ex → _model_route_ex（三元返回：agent, why, in_scope）
        if agent_id is None:
            return None, "替身：判不出", True
        hit = next((a for a in agents if a["id"] == agent_id), None)
        if not hit:
            return None, "替身：名单外「%s」" % agent_id, True
        return hit, "模型判定为「%s」%s" % (hit["name"], note), True
    return _fake


def main():
    orig = D._model_route_ex

    # ── 1. 接线：模型给什么就用什么 ──────────────────────────────
    print("\n── 接线：模型判定直接生效 ──")
    D._ROUTE_CACHE.clear()
    D._model_route_ex = stub_model("learning")
    a, how, why = D.route_agent("我的孩子寒假快到了，出一个寒假语文学习规划时间表", fake_cfg("llm"))
    check("llm：模型判 learning 就用 learning", a["id"] == "learning", "得到 %s（%s）" % (a["id"], why))
    check("llm：来源标记为 model", how == "model", "how=%s" % how)

    # ── 2. 缓存：同一句第二次不再调模型 ──────────────────────────
    print("\n── 缓存：同句第二次不重复调用 ──")
    calls = {"n": 0}

    def counting(question, cfg, agents, rid_hint=""):
        calls["n"] += 1
        return stub_model("learning")(question, cfg, agents, rid_hint)

    D._ROUTE_CACHE.clear()
    D._model_route_ex = counting
    q = "孩子学围棋还是学编程好"
    D.route_agent(q, fake_cfg("llm"))
    D.route_agent(q, fake_cfg("llm"))
    check("同句第二次走缓存，只调一次模型", calls["n"] == 1, "实际调用 %d 次" % calls["n"])

    # ── 3. 回落：模型判不出 → 词根 ──────────────────────────────
    print("\n── 回落链：模型判不出 → 词根 → general ──")
    D._ROUTE_CACHE.clear()
    D._model_route_ex = stub_model(None)
    a, how, why = D.route_agent("孩子数学一直不太好，怎么系统补上来？", fake_cfg("llm"))
    check("模型判不出 → 回落词根命中「数学」learning",
          a["id"] == "learning" and how == "rule", "得到 %s/%s" % (a["id"], how))

    D._ROUTE_CACHE.clear()
    D._model_route_ex = stub_model(None)
    # 这句不含任何专家关键词（「成长规划」「学习计划」这类都在 general 词表里，会命中词根），
    # 用它才能验到「词根也不中 → fallback」这一段。
    a, how, why = D.route_agent("这件事我该怎么办", fake_cfg("llm"))
    check("模型判不出 + 词根不中 → general fallback",
          a["id"] == "general" and how == "fallback", "得到 %s/%s（%s）" % (a["id"], how, why))

    # ── 4. 名单外 id 不许被塞进来 ───────────────────────────────
    print("\n── 防错：名单外 id 必须回落 ──")
    D._ROUTE_CACHE.clear()
    D._model_route_ex = stub_model("nonexistent_agent")
    a, how, why = D.route_agent("孩子英语一直掉队，怎么补", fake_cfg("llm"))
    check("名单外 id → 回落词根，不塞进不存在的专家",
          a["id"] == "learning" and how == "rule", "得到 %s/%s" % (a["id"], how))

    # ── 5. 病根验证：形态词抢学科（这是本次改动的起因）──────────
    print("\n── 病根：形态词「时间表」不该抢学科（ADR-0051 起因）──")
    D._ROUTE_CACHE.clear()
    D._model_route_ex = orig          # 真模型函数，但 llm_ready=False 会被提前拦住
    q = "我的孩子寒假快到了，出一个寒假语文学习规划时间表"
    a_rule, _, _ = D.route_agent(q, fake_cfg("rule"))
    # 实测：该题在 rule 口径下经「学科学习语境让路」（语数外科名+学习行为词，
    # _GATE_SUBJECTS/_GATE_ACTIONS 段）归 learning，病根（被「时间表」抢给 general）
    # 已不复现——此行为在 HEAD 已存在，非 2026-12-18 _LEARNING_CONTEXT_WORDS 新增所致
    # （本题不含 _LEARNING_CONTEXT_WORDS 任何成员，走的是既有的学科让路段）。
    # 定律五自查：_LEARNING_CONTEXT_WORDS 属 rule 内部词表细化，带「题面不含政策关键词」
    # 安全闸门，llm 主口径不走 _route_by_rule，故不另设回退开关。
    check("rule 口径病根已不复现：归 learning（学科学习语境让路）",
          a_rule["id"] == "learning", "得到 %s" % a_rule["id"])

    D._ROUTE_CACHE.clear()
    D._model_route_ex = stub_model("learning")   # 模型按学科判（等价于线上实测结果）
    a_llm, _, _ = D.route_agent(q, fake_cfg("llm"))
    check("llm 口径：按学科归 learning",
          a_llm["id"] == "learning", "得到 %s" % a_llm["id"])

    # ── 6. 追问继承：两种口径都先做，不看模型 ────────────────────
    print("\n── 追问继承（两种口径都要先做）──")
    D._ROUTE_CACHE.clear()
    D._model_route_ex = stub_model("learning")   # 模型想说别的，也要被追问继承压住
    for mode in ("llm", "rule"):
        D._ROUTE_CACHE.clear()
        a, how, _ = D.route_agent("那具体怎么安排", fake_cfg(mode), prev_agent="admission", ask_round=1)
        check("%s 口径：追问沿用上一轮 admission" % mode,
              a["id"] == "admission" and how == "inherit", "得到 %s/%s" % (a["id"], how))

    D._model_route_ex = orig

    print()
    if FAIL:
        print("失败 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        return 1
    print("✅ 全部通过（%d 项断言）" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
