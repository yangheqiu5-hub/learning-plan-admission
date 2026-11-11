# -*- coding: utf-8 -*-
"""合成 · 报告生成。

报告是答复的结构化版本：标题、章节、分阶段计划。
和问答共用同一份证据与槽位，不重新检索。
"""
import json
import re
import sys

from core.child import child_brief
from core.llm import llm_complete, llm_ready

def build_report(question, agent, child, slots, evidence, gate, kind, cfg):
    brief = {k: v for k, v in child.items() if k not in ("id", "learned")}
    if llm_ready(cfg):
        try:
            out = llm_complete(
                cfg,
                [
                    {
                        "role": "system",
                        "content": "你是学业规划报告撰写器。只输出 JSON，不要 markdown 代码块。结构："
                        "{\"title\":\"\",\"summary\":\"\",\"sections\":[{\"heading\":\"\",\"body\":\"\"}],"
                        "\"plan\":[{\"phase\":\"\",\"focus\":\"\",\"actions\":\"\"}],\"first_step\":\"\"}",
                    },
                    {
                        "role": "user",
                        "content": "孩子档案：%s\n家长问题：%s\n已知信息：%s\n参考资料：%s\n"
                        "请生成一份可交付的规划建议书：现状判断、目标设定、分阶段行动（3—4 个阶段）、依据说明。"
                        % (json.dumps(brief, ensure_ascii=False), question, json.dumps(slots, ensure_ascii=False),
                           json.dumps([{"t": e["title"], "c": e["content"][:200]} for e in evidence], ensure_ascii=False)),
                    },
                ],
                max_tokens=1600,
            )
            m = re.search(r"\{[\s\S]*\}", out or "")
            if m:
                data = json.loads(m.group(0))
                data["evidence"] = evidence
                data["gate"] = gate
                data["agent"] = agent["name"]
                data["child_brief"] = child_brief(child)
                return data
        except Exception as exc:
            sys.stderr.write("[report] 模型生成失败：%s\n" % exc)

    return {
        "title": "%s 学业规划建议书" % (child.get("name") or "孩子"),
        "summary": "本报告基于当前档案信息与检索资料生成，聚焦一个核心问题，给出可执行的分阶段安排。",
        "sections": [
            {"heading": "一、现状判断", "body": "当前档案信息为：%s。本次聚焦问题：%s。已知信息：%s。" % (child_brief(child), question, "；".join("%s=%s" % (k, v) for k, v in slots.items()) or "无额外补充")},
            {"heading": "二、目标设定", "body": "短期（1 个月内）建立可观察的行为基线；中期（1 学期）形成稳定习惯；长期（1 学年）看到可验证的产出。"},
            {"heading": "三、判断依据", "body": "本报告引用 %d 条资料，均标注来源与发布年份。未标注年份的资料仅作方法参考，不作为事实依据。" % len(evidence)},
        ],
        "plan": [
            {"phase": "第 1—2 周", "focus": "建立基线", "actions": "连续记录 5 天的关键数据，不做任何干预，先看清现状。"},
            {"phase": "第 3—6 周", "focus": "单点干预", "actions": "只改一个变量（任务切分或启动动作），每周复盘一次。"},
            {"phase": "第 7—12 周", "focus": "固化与扩展", "actions": "把有效的做法固化为固定流程，再叠加第二个变量。"},
        ],
        "first_step": "今晚用 5 分钟记下一条基线数据。",
        "evidence": evidence,
        "gate": gate,
        "agent": agent["name"],
        "child_brief": child_brief(child),
    }
