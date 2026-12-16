"""回答闸门的离线验收（ADR-0088）。

为什么要离线钉住：这四道闸门都是「模型自觉靠不住、改由代码兜住」的结构约束，
一旦回归就是硬错（3+1+2 的答案里出现「物理+化学+历史」、首句被切成半句、
必答要点漏项、L5 超长无人管）。这里用合成输入把每条规则的正反面都钉死：

1. `answer_gate.apply_scope`：3+1+2 删不可能组合行，3+3 不删，长段落不删；
2. `answer_gate.scope_of`：读语料 frontmatter 的「适用范围」；
3. `answer_gate.check_points`：要点齐/缺、要点级 when 生效；
4. `answer_gate.trim_sections`：未超限透传、超限保尾章、无小节边界硬截；
5. `server.OpenTrim._split`：冒号后不断、续说词前不断、「不是…而是」不断、正常断。

用法：.venv\\Scripts\\python.exe tests/offline/qc_answer_gate_check.py   （离线，无参数）
"""

import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from core import answer_gate as G          # noqa: E402

FAIL = []


def check(title, ok, detail=""):
    print(("  ✅ " if ok else "  ❌ ") + title + ("" if ok else "：" + str(detail)[:300]))
    if not ok:
        FAIL.append(title)


def td_scope():
    print("\n[1] 语料口径（E-14 scope）")
    sc = G.scope_of("06-073_2.1第一梯队：物化同选（覆盖率≥95%）.md")
    check("北京口径文件取到「北京」", sc.startswith("北京"), sc)
    sc2 = G.scope_of("01-001_1.1一句话定义.md")
    check("全国通用文件取到「全国」", sc2.startswith("全国"), sc2)
    check("不存在的文件返回空串", G.scope_of("no-such-file.md") == "",
          G.scope_of("no-such-file.md"))

    ev = [{"id": 1, "file_name": "06-073_2.1第一梯队：物化同选（覆盖率≥95%）.md",
           "content": "物理+化学+历史 706 人 理+人文交叉\n物理+化学+生物 覆盖率 96%\n"}]
    out, info = G.apply_scope(ev, "河北3+1+2 物理类有哪些组合", rid="T1",
                             question_mode="3+1+2")
    body = out[0]["content"]
    check("3+1+2 删掉「物理+化学+历史」组合行", "物理+化学+历史" not in body, body)
    check("3+1+2 保留合法组合行", "物理+化学+生物" in body, body)
    check("删行计数正确", info["dropped_lines"] == 1, info)
    check("证据补上 scope 字段", out[0].get("scope", "").startswith("北京"), out[0].get("scope"))

    ev2 = [{"id": 1, "file_name": "06-073_2.1第一梯队：物化同选（覆盖率≥95%）.md",
            "content": "物理+化学+历史 706 人\n"}]
    out2, info2 = G.apply_scope(ev2, "北京6选3 有哪些组合", rid="T2", question_mode="3+3")
    check("3+3 不删「物理+化学+历史」", "物理+化学+历史" in out2[0]["content"], out2)
    check("3+3 删行计数为 0", info2["dropped_lines"] == 0, info2)

    long_line = "说明：" + "物理+化学+历史 这三个科目同时选在部分省份是被允许的，因为 3+3 制度下没有首选科目互斥限制，" * 3
    ev3 = [{"id": 1, "file_name": "06-073_2.1第一梯队：物化同选（覆盖率≥95%）.md",
            "content": long_line}]
    out3, info3 = G.apply_scope(ev3, "河北3+1+2 物理类有哪些组合", rid="T3",
                                question_mode="3+1+2")
    check("长段落（>120 字）不删，只留痕", info3["dropped_lines"] == 0, info3)


def td_points():
    print("\n[2] 必答要点（G-18 check_points）")
    cfg = {"point_groups": [
        {"id": "g1", "when": ["选科"], "points": [
            {"id": "a", "desc": "A 要点", "match": ["覆盖率"]},
            {"id": "b", "desc": "B 要点", "match": ["风险"]},
            {"id": "c", "desc": "C 要点", "match": ["数学"], "when": ["怎么选"]},
        ]},
        {"id": "g2", "when": ["组合"], "points": [
            {"id": "d", "desc": "D 要点", "match": ["物化生"]},
        ]},
    ]}
    n, miss = G.check_points(cfg, "选科怎么选", "覆盖率很高，风险是扎堆，数学弱就选历史")
    check("全中时 checked=3 且无缺失", n == 3 and not miss, (n, miss))
    n, miss = G.check_points(cfg, "选科怎么选", "覆盖率很高")
    check("缺 B/C 时两条都报出来", [m["id"] for m in miss] == ["b", "c"], miss)
    n, miss = G.check_points(cfg, "选科的注意事项", "覆盖率很高，风险是扎堆")
    check("要点级 when 生效：没问「怎么选」时 C 不校验", n == 2, (n, miss))
    n, miss = G.check_points(cfg, "今天天气", "随便")
    check("问题不命中任何要点组 → 不校验", n == 0 and not miss, (n, miss))
    n, miss = G.check_points({}, "选科", "随便")
    check("配置为空不崩", n == 0 and not miss, (n, miss))

    msgs = G.rewrite_prompt("选科怎么选", "覆盖率很高", miss or [{"id": "x", "desc": "X"}])
    check("补写 prompt 是 system+user 两条", len(msgs) == 2 and msgs[-1]["role"] == "user", msgs)


def td_trim():
    print("\n[3] 超长裁剪（G-12 trim_sections）")
    body = "## 一、先说结论\n" + "结论" * 20 + "\n" + \
           "## 二、展开\n" + "展开" * 100 + "\n" + \
           "## 三、再展开\n" + "更多" * 100 + "\n" + \
           "## 下一步可以问\n「问题1」\n「问题2」\n「问题3」\n"
    out, did = G.trim_sections(body, 100000)
    check("未超限原样返回", (not did) and out == body, did)
    out, did = G.trim_sections(body, 300)
    check("超限时被裁剪", did and len(out) <= 300 + 120, (did, len(out)))
    check("尾章「下一步可以问」保留", "下一步可以问" in out and "问题3" in out, out[-200:])
    check("裁剪有显式说明，不静默丢", "篇幅所限" in out, out[-200:])
    out, did = G.trim_sections("没有小节的" + "长文本" * 200, 50)
    check("无小节边界时硬截并说明", did and len(out) <= 50 + 40, (did, len(out)))

    print("\n[3b] 补写插入位置（insert_before_tail）")
    src = "## 一、结论\n正文\n## 下一步可以问\n「问1」\n"
    out2 = G.insert_before_tail(src, "## 这几点也需要一并看\n补写内容")
    check("补写块插在尾章之前", out2.index("一并看") < out2.index("下一步可以问"), out2)
    check("尾章仍在最后", out2.rstrip().endswith("「问1」"), out2)
    out3 = G.insert_before_tail("只有一段正文", "块")
    check("无小节时直接追加", out3.strip().endswith("块"), out3)
    check("空块不改正文", G.insert_before_tail(src, "  ") == src, G.insert_before_tail(src, "  "))


def td_opentrim():
    print("\n[4] 首句断句（OpenTrim._split）")
    import server
    t = server.OpenTrim(40, rid="T9")

    def split(s):
        return t._split(s)

    s1 = "“3+1+2”模式下物理类有 6 种选科组合：首选物理，再从化学、生物学、思想政治、地理 4 门里选 2 门。"
    out = split(s1)
    check("冒号/续说（再从…）处不断，保留原句", "组合。首选物理" not in out, out)
    check("不断时原样返回（交给 G-12 告警）", out == s1, out)

    s2 = "“3+1+2”模式下物理类的十二种组合里，专业覆盖率最高的那一档是物化生，接近百分之九十六。"
    out = split(s2)
    check("正常对等分叉处断开", "。" in out[:40], out)

    s3 = "这不是选科的问题，而是学习习惯和作业效率的问题，要从每天的作业安排开始调整。"
    out = split(s3)
    check("「不是…而是」不断", "问题。而是" not in out, out)

    s4 = "物理类组合的覆盖率差异非常大，其中含化学的组合明显更高，家长可以按目标专业反推。"
    out = split(s4)
    check("含化学…处断开后可读（不在冒号后）", "。其中" not in out, out)


def main():
    td_scope()
    td_points()
    td_trim()
    td_opentrim()
    print("\n" + ("✅ 全部通过" if not FAIL else "❌ 失败 %d 项：%s" % (len(FAIL), "；".join(FAIL))))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
