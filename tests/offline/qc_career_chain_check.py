#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选科—专业—就业关联提醒 离线验收（ADR-0086）。

用法：python qc_career_chain_check.py（离线、无参数）
覆盖：
  1. config intent.career_chain 配置齐全（开关/触发词/对话文案/报告块标题文案/学段）
  2. 对话固定提醒：命中触发词才追加；无关题不追加；关闭开关全关；答案已含不重复
  3. 直答提示词 / 拆分子答案提示词 / 两份问诊剧本 / 报告公共骨架都带关联规则
  4. 报告固定块：高中出、初中不出、关闭不出；插入位置在「阶段执行规划」后、
     「目标院校与学科优势」前，后续板块编号自动顺延
"""
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import server  # noqa: E402
from core.config import load_config  # noqa: E402
from core.plugins import load_experts  # noqa: E402
from layers.compose.prompt import build_messages  # noqa: E402
from layers.compose.report import (DEFAULT_REPORT_PLAYBOOK, career_chain_section,  # noqa: E402
                                   insert_school_block)

FAIL, OK = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print("✅ %s" % name)
    else:
        FAIL.append(name)
        print("❌ %s %s" % (name, detail))


def main():
    cfg = load_config()
    cc = ((cfg.get("intent") or {}).get("career_chain") or {})
    check("配置 intent.career_chain 存在且启用",
          isinstance(cc, dict) and cc.get("enabled") is True
          and bool(cc.get("dialog_text")) and bool(cc.get("report_text"))
          and bool(cc.get("trigger_words")), json.dumps(cc, ensure_ascii=False)[:120])
    check("对话固定句与报告块文案含核心口径（选科→专业→就业 / 报不了）",
          "选科" in (cc.get("dialog_text") or "") and "报不了这个专业" in (cc.get("dialog_text") or "")
          and "就业" in (cc.get("dialog_text") or "")
          and "选科" in (cc.get("report_text") or "") and "就业" in (cc.get("report_text") or ""))

    # ── 2. 对话固定提醒 ───────────────────────────────────────────
    q_hit = "孩子想学临床医学，选科怎么选？"
    note = server._career_chain_note(q_hit, cfg)
    check("命中触发词（选科/临床医学/专业）→ 追加固定提醒（标题「重要提醒」）",
          note.startswith("\n\n**重要提醒**") and cc["dialog_text"] in note,
          repr(note[:60]))
    check("职业问法（想当医生）也触发",
          bool(server._career_chain_note("孩子以后想当医生", cfg)))
    check("无关题（写作业拖拉）不追加",
          server._career_chain_note("孩子写作业拖拉怎么办", cfg) == "")
    check("答案里已含固定句 → 不重复追加",
          server._career_chain_note(q_hit, cfg, "前文…" + cc["dialog_text"]) == "")
    cfg_off = json.loads(json.dumps(cfg, ensure_ascii=False))
    cfg_off["intent"]["career_chain"]["enabled"] = False
    check("enabled=false 全关（对话+报告）",
          server._career_chain_note(q_hit, cfg_off) == ""
          and career_chain_section(cfg_off, {"grade": "高一"},
                                   [{"role": "user", "content": "想学临床医学怎么选科"}]) == "")

    # ── 3. 提示词 / 剧本规则 ──────────────────────────────────────
    exps = {a["id"]: a for a in load_experts(cfg=cfg)}
    ag = exps.get("admission") or {"id": "admission", "name": "高中选科", "persona": "", "slots": []}
    msgs = build_messages("高一选科怎么选", ag, {"grade": "高一"}, {}, [], {}, "GENERAL")
    sys_msg = (msgs[0].get("content") or "") if msgs else ""
    check("直答统一要求含「选科—专业—就业关联」规则（含硬说法 + 不限选科不编门槛）",
          "选科—专业—就业关联要讲透" in sys_msg
          and "高考就报不了这个专业" in sys_msg and "不限选科时不要编门槛" in sys_msg)
    sub_msgs = build_messages("高一数学怎么学", ag, {"grade": "高一"}, {}, [], {}, "GENERAL",
                              mode="split_sub")
    sub_sys = (sub_msgs[0].get("content") or "") if sub_msgs else ""
    check("拆分一路子答案提示词也含关联规则",
          "选科—专业—就业关联" in sub_sys and "不选对应科目" in sub_sys)
    for p in ("plugins/admission/playbook.md", "plugins/learning/playbook.md"):
        txt = io.open(os.path.join(ROOT, p), encoding="utf-8").read()
        check("%s 对话与报告都加关联规则" % p,
              "选科—专业—就业关联要讲透" in txt and "报不了这个专业" in txt
              and "选科与专业就业关联提醒" in txt)
    check("报告公共骨架 DEFAULT_REPORT_PLAYBOOK 含关联规则",
          "选科→专业报考资格→就业" in DEFAULT_REPORT_PLAYBOOK
          and "选科与专业就业关联提醒" in DEFAULT_REPORT_PLAYBOOK)

    # ── 4. 报告固定块与插入顺序 ───────────────────────────────────
    msgs_hs = [{"role": "user", "content": "孩子想往物理学和生物学两个方向发展"}]
    sec_hi = career_chain_section(cfg, {"grade": "高一"}, msgs_hs)
    check("高中报告固定块返回配置文案", sec_hi == cc.get("report_text"), repr(sec_hi[:40]))
    check("初中报告不出固定块",
          career_chain_section(cfg, {"grade": "初二"}, msgs_hs) == "")
    md = "## 四、家长疑问回应\n\nx\n\n## 五、阶段执行规划\n\nplan\n\n## 六、给您的提醒\n\nwarn\n\n## 七、下一步可以问\n\nq\n"
    md, ok1 = insert_school_block(md, "### 物理学\n| A+ | 北大 |", title="目标院校与学科优势")
    md, ok2 = insert_school_block(md, sec_hi, title=cc.get("report_title") or "选科与专业就业关联提醒")
    check("报告注入顺序：阶段执行规划 → 关联提醒 → 目标院校与学科优势 → 原六顺延为八",
          ok1 and ok2
          and md.index("## 五、阶段执行规划") < md.index("## 六、选科与专业就业关联提醒")
          < md.index("## 七、目标院校与学科优势") < md.index("## 八、给您的提醒"),
          md[:260].replace("\n", " | "))

    print()
    if FAIL:
        print("失败 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        return 1
    print("全部通过（%d 项断言）" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
