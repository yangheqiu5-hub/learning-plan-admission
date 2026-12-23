#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qc_adr0100_check.py —— ADR-0100 七项终稿后验离线回归。

覆盖：
  1. 制度判定（北京单省 3+3 / 外省全国不误套 / 双省不判）
  2. 目录与证据层：结构化 system_mode/training/display_scope，跨制度标 incompatible 但不删整份
  3. 内部词清洗（家长课/授课版/第N讲 → 通用培训资料（非官方），保留非官方层级）
  4. 提示词：3+3 制度口径、外省对照标注、培训来源层级与条件句要求
  5. 终稿后验 finalize_answer：制度隔离（保留否定/对比）、G-19 声明与日期标注、
     W-15 官方缺口声明、通用培训资料提示、无自述个人状态条件化
  6. W-14 结构化 official_gap + 高风险确定性兜底；W-15 只认官方层覆盖
  7. OpenTrim 数字开头要断、真标题/列表/代码块/加粗不误断
  8. 挑证 _mode_guard：full 必须由同制度非培训证据支撑，否则降 partial

用法：.venv\\Scripts\\python.exe tests/offline/qc_adr0100_check.py
口径：任何一条 ❌ 都 exit 1；不需要任何服务、模型或网络。
"""
import copy
import datetime
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

TMP = os.path.join(ROOT, ".qc_tmp")
CFG = os.path.join(TMP, "adr0100-cfg.json")
FAIL, OK = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print("✅ %s" % name)
    else:
        FAIL.append(name)
        print("❌ %s %s" % (name, detail))


def prep_cfg():
    os.makedirs(TMP, exist_ok=True)
    cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    app = cfg.setdefault("app", {})
    app["host"] = "127.0.0.1"
    app["share_pin"] = ""
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return cfg


prep_cfg()
os.environ["QC_SKIP_OPEN"] = "1"
appconfig = __import__("core.config", fromlist=["config"])
appconfig.CONFIG_PATH = CFG
appconfig._LAST_GOOD["cfg"] = None
import server  # noqa: E402
from core import child as child_mod  # noqa: E402
from core import answer_gate as G  # noqa: E402
from layers import rag as R  # noqa: E402
from layers.compose import prompt as P  # noqa: E402

LABEL = G.TRAINING_LABEL
ROWS = [json.loads(x) for x in open(os.path.join(ROOT, "data", "kb_files.jsonl"), encoding="utf-8") if x.strip()]


print("\n── 1. 制度判定 question_mode ──")
check("字面 3+1+2 优先 → 3+1+2", child_mod.question_mode("3+1+2 模式下首选物理还是历史") == "3+1+2")
check("北京单省 → 3+3", child_mod.question_mode("北京高一怎么选科") == "3+3")
check("多省同题 → 不判", child_mod.question_mode("北京和广东选科模式有什么不同") == "")
check("题面无省，档案北京 → 3+3", child_mod.question_mode("高一选科怎么选", {"province": "北京"}) == "3+3")
check("全国/外省不套档案省", child_mod.question_mode("全国选科模式有哪些", {"province": "北京"}) == ""
      and child_mod.question_mode("外省选科怎么安排", {"province": "北京"}) == "")

print("\n── 2. 目录与证据层：结构化制度/来源，跨制度不删整份 ──")
NEW_FIELDS = ("region", "system_mode", "audience", "source_tier", "source_relation", "display_scope")
check("目录 1043 行全部带新结构化字段", len(ROWS) == 1043 and all(all(k in r for k in NEW_FIELDS) for r in ROWS))
TRAIN = [r for r in ROWS if r.get("source_tier") == "non_official_training"]
check("15 份培训资料标非官方培训、展示名统一", len(TRAIN) == 15
      and all(r.get("display_scope") == LABEL for r in TRAIN))
check("培训行展示名不含内部词", all(not G.internal_word_hits(r.get("display_scope") or "") for r in TRAIN))
check("培训资料按讲归制度（第5讲 3+1+2 / 第6讲 3+3）",
      {"3+1+2", "3+3"} <= {r.get("system_mode") for r in TRAIN},
      {r.get("file"): r.get("system_mode") for r in TRAIN})
BJ = next(r for r in ROWS if str(r.get("scope", "")).startswith("北京")
          and r.get("system_mode") == "3+3" and r.get("source_tier") != "non_official_training")
FOREIGN = next(r for r in ROWS if r.get("system_mode") == "3+1+2"
               and r.get("source_tier") != "non_official_training")
TR = next(r for r in TRAIN if r.get("system_mode") == "3+1+2")

evs = [
    {"id": 1, "file_name": BJ["file"], "title": BJ["title"], "content": "北京实行 3+3，六选三。"},
    {"id": 2, "file_name": FOREIGN["file"], "title": FOREIGN["title"], "content": "首选物理，再选两门，历史类组合。"},
    {"id": 3, "file_name": TR["file"], "title": TR["title"], "content": "第5讲讲 3+1+2 的首选科目。"},
]
scoped, sinfo = G.apply_scope(copy.deepcopy(evs), "北京高一学生怎么选科", rid="qc", child={"province": "北京"})
check("E-14 制度=3+3，异制度/培训证据均保留（3 段都在）", sinfo["mode"] == "3+3" and len(scoped) == 3, sinfo)
check("北京同制度证据 relation=local、不标 incompatible",
      scoped[0].get("scope_relation") == "local" and not scoped[0].get("incompatible"))
check("全国通用 3+1+2 证据标 foreign/incompatible 且写明外省对照",
      scoped[1].get("incompatible") is True and scoped[1].get("scope_relation") == "foreign"
      and "外省对照，不适用于本题" in scoped[1].get("scope_display", ""), scoped[1])
check("培训证据标 training/source_label、跨制度同样 incompatible",
      scoped[2].get("training") is True and scoped[2].get("source_label") == LABEL
      and "家长课" not in scoped[2].get("scope_display", "")
      and "授课版" not in scoped[2].get("scope_display", "")
      and scoped[2].get("incompatible") is True, scoped[2])
check("info.mismatch_items/training_items 计数", sinfo["mismatch_items"] >= 2 and sinfo["training_items"] == 1, sinfo)

cand = [{"id": 1, "file_name": BJ["file"], "title": BJ["title"], "source": BJ["file"], "scope": BJ["scope"]},
        {"id": 2, "file_name": TR["file"], "title": TR["title"], "source": TR["file"]}]
R._annotate_modes(cand)
check("_annotate_modes 候选补制度/培训/展示名",
      cand[0].get("system_mode") == "3+3" and not cand[0].get("training")
      and cand[1].get("training") is True and cand[1].get("scope_display") == LABEL, cand)
lines = R._pick_lines(cand)
check("_pick_lines 候选行带来源层级与制度",
      len(lines) == 2 and "3+3" in lines[0] and LABEL in lines[1], lines)

print("\n── 3. 内部词清洗 ──")
raw = "根据家长课第5讲-授课版：物化组合覆盖率高。"
cleaned = G.clean_internal_words(raw)
check("内部词全部替换为通用培训资料（非官方）",
      not G.internal_word_hits(cleaned) and LABEL in cleaned
      and "（非官方）（非官方）" not in cleaned and cleaned.count("（非官方）") >= 1, cleaned)
check("内部词审计：命中即报", G.internal_word_hits(raw) and not G.internal_word_hits(cleaned))
for _raw, _want in (
        ("通用培训资料口径（非官方），仅供参考。", "通用培训资料口径（非官方），仅供参考。"),
        ("通用培训资料（非官方）口径（非官方），仅供参考。", "通用培训资料口径（非官方），仅供参考。"),
        ("通用培训资料（非官方）口径，仅供参考。", "通用培训资料口径（非官方），仅供参考。")):
    _got = G.clean_internal_words(_raw)
    check("非官方口径不重复套壳：" + _raw[:18], _got == _want, _got)

print("\n── 4. 提示词制度口径与来源层级 ──")
msgs = P.build_messages("北京高一学生怎么选科？",
                       {"id": "general", "name": "规划助手", "persona": "", "slots": []},
                       {"province": "北京", "grade": "高一"}, {},
                       copy.deepcopy(scoped), {}, "L1", coverage={"status": "full"})
blob = "\n".join(str(m.get("content") or "") for m in msgs)
check("system 写明本题按 3+3（6 选 3）口径", "3+3（6 选 3" in blob or "3+3（6 选 3，不分首选科目）" in blob)
check("参考资料标异制度外省对照", "制度：3+1+2（外省对照，不适用于本题）" in blob, blob[-900:])
check("参考资料标培训来源层级且无内部词", "来源层级：%s" % LABEL in blob and not G.internal_word_hits(blob))
check("来源层级提示要求条件句/以官方目录为准", "必须写成条件句" in blob and "不得写成确定结论" in blob)
tr_prov_ev = [{"id": 1, "file_name": TR["file"], "title": TR["title"],
               "scope": "河北/石家庄", "training": True}]
msgs2 = P.build_messages("北京高一学生怎么选科？",
                         {"id": "general", "name": "规划助手", "persona": "", "slots": []},
                         {"province": "北京", "grade": "高一"}, {}, tr_prov_ev, {}, "L1",
                         coverage={"status": "full"})
blob2 = "\n".join(str(m.get("content") or "") for m in msgs2)
check("ADR-0100 评审：培训证据不进入【口径归属】省份来源",
      "口径归属" not in blob2 and "河北口径" not in blob2, blob2[-600:])

print("\n── 5. 终稿后验 finalize_answer ──")
TODAY = datetime.date(2026, 12, 23)
ans = ("孩子的选科早已定下，现在正是选科窗口。\n"
       "北京考生首选历史更有优势，历史类组合专业覆盖率约 70%。\n"
       "北京没有首选科目，3+1+2 的物理类不适用于北京。\n"
       "以广东为例，3+1+2 首选历史也可报多数专业。\n"
       "如果孩子尚未选科，可先观察学科兴趣。")
out, info = G.finalize_answer("北京高一怎么选科", ans, evidence=[],
                              audit={"mode": "3+3"}, today=TODAY)
check("P0 异制度正断言已剥离", "北京考生首选历史" not in out and "历史类组合专业覆盖率" not in out, out[:200])
check("P0 前置 3+3 口径说明", out.startswith("说明：本题按 3+3（6 选 3）口径作答") and info["mode_removed"] >= 1, out[:160])
check("P0 否定句/外省对比句保留", "北京没有首选科目" in out and "以广东为例" in out)
negate = "北京 3+3 不设首选科目，也不区分物理类与历史类；北京没有首选科目。"
neg_out, neg_info = G.finalize_answer("北京高一怎么选科", negate, evidence=[],
                                      audit={"mode": "3+3"}, today=TODAY)
check("P0 否定式「不设/不区分」不误剥异制度句",
      neg_info["mode_removed"] == 0 and "不设首选科目" in neg_out
      and "不区分物理类" in neg_out, neg_out[:200])
check("P1 无自述个人状态改写为条件句", "早已定下" not in out and "如果孩子尚未选科" in out and info["state_fixed"] >= 1)

cond = "如果孩子已经选定选科，请核对目标专业要求；若尚未选科，是否仍在窗口请以学校安排为准。"
cout, cinfo = G.finalize_answer("高一怎么选科", cond, evidence=[], audit={"mode": "3+3"}, today=TODAY)
check("P1 条件句/澄清问句原样保留", cout == cond and cinfo["state_fixed"] == 0, cout)

ans2 = ("2027届高考报名已在2026年11月1日至7日进行，补报时间是2026年10月15日。"
        "2025年的旧规定不适用。2027年3月10日还有安排。没赶上的话可以顺延一年。")
out2, info2 = G.finalize_answer("北京高二选科现在该报名吗？", ans2, evidence=[],
                                audit={"mode": "3+3", "cohort": {"year": 2028, "grade": "高二"}},
                                today=TODAY)
check("G-19 前置确定性声明：上届不是本轮窗口",
      out2.startswith("说明：以下引用的 2027 届（上届）") and "不是 2028 届高二孩子本轮可走的窗口" in out2
      and "不承诺顺延" in out2 and "G-19" in info2["declarations"], out2[:180])
check("G-19 已过日期标（2027届，已过）",
      "2026年11月1日至7日（2027届，已过）" in out2
      and "2026年10月15日（2027届，已过）" in out2, out2)
check("G-19 未来日期/超范围旧年份不标已过",
      "2027年3月10日（2027届，已过）" not in out2 and "2025年（2027届，已过）" not in out2)
check("G-19 不承诺顺延一年", "顺延一年" not in out2 and "通常按年度发布" in out2)

train_ev = {"file_name": TR["file"], "title": TR["title"], "scope": TR["scope"], "credibility": "经验判断"}
out3, info3 = G.finalize_answer("北京高一什么时候选科报名？", "孩子可以关注选科和报名时间。",
                                evidence=[train_ev], audit={"mode": "3+3", "web_gap": {"missing": "官方选科报名时间节点"}},
                                today=TODAY)
check("W-15 必写缺口声明（含省份、以官方通知为准）",
      out3.startswith("说明：目前可核实的公开资料暂缺北京官方原文")
      and "未找到能直接支撑该缺项的官方材料" in out3 and "W-15" in info3["declarations"], out3[:240])
check("通用培训资料声明：非官方/非北京本地数据/不用于个人结论",
      "SOURCE" in info3["declarations"] and "通用培训资料（非官方）" in out3
      and "非北京本地数据" in out3 and "不用于该生的个人报考结论" in out3, out3[:400])
check("G-19/W-15/SOURCE 声明顺序：G19 最前、W15 次之、SOURCE 最后",
      out3.index("未找到能直接支撑该缺项的官方材料") < out3.index("通用培训资料（非官方）") ,
      info3["declarations"])
check("W-15 状态：触发=1、首稿未披露=0、终稿确定性补句=1",
      info3["w15_triggered"] is True and info3["w15_draft_disclosed"] is False
      and info3["w15_injected"] is True, info3)
already_ans = "未找到能直接支撑该缺项的官方材料，以下仅供参考。"
out5, info5 = G.finalize_answer("北京高一什么时候选科报名？", already_ans,
                                evidence=[train_ev],
                                audit={"mode": "3+3", "web_gap": {"missing": "官方选科报名时间节点"}},
                                today=TODAY)
check("W-15 首稿已披露则不重复补句、状态如实",
      info5["w15_triggered"] is True and info5["w15_draft_disclosed"] is True
      and info5["w15_injected"] is False and "W-15" not in info5["declarations"], info5)

out4, _ = G.finalize_answer("高一怎么选科", "家长您好。", evidence=[], audit={"mode": "3+3"}, today=TODAY)
check("无缺口/无培训/无届别时不加声明", out4 == "家长您好。", out4)

# Q4 live 事故回归：首部 SOURCE 声明不够，培训口径的院校/专业报考断言必须逐句归属。
train_evs = [
    {"id": 1, "file_name": TR["file"], "title": TR["title"], "training": True},
    {"id": 2, "file_name": TR["file"], "title": TR["title"], "training": True},
    {"id": 3, "title": "普通高等学校招生体检工作指导意见", "credibility": "官方规则（逐条核实）"},
]
q4_ans = ("临床医学多数院校要求物理、化学必选，生物不是硬门槛。\n"
          "- 绝大多数院校的临床医学要求物理、化学两科必选；生物是加分项，不是必选 [1][2]。\n"
          "- 顶尖医学院校的临床医学通常要求物理、化学、生物三科齐全，目标院校层次越高，生物越不可少 [1]。\n"
          "- 所以结论是：物化必选，生物按目标院校层次决定。\n"
          "- 国家规定，医学类各专业色弱即不能录取 [3]。\n"
          "- 家长动作：逐校核对当年招生章程，具体以官方通知为准。\n"
          "若孩子色觉正常，可按物理化学打底再决定第三科。")
q4_out, q4_info = G.finalize_answer("想学临床医学，选科必须是物化生吗？色弱会不会被退档？",
                                    q4_ans, evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
q4_lines = q4_out.split("\n")
_claim_lines = [x for x in q4_lines if "通用培训资料口径（非官方）" in x]
check("Q4 回归：培训来源的报考断言逐句标非官方口径 + 逐校查当年目录",
      q4_info["training_claims"] >= 4 and len(_claim_lines) >= 4
      and "需逐校查当年招生专业目录和招生章程" in q4_out, (q4_info["training_claims"], q4_out[:800]))
check("Q4 回归：带官方引用 [3] 的结论不被误标",
      any("医学类各专业色弱即不能录取 [3]" in x and "通用培训资料口径" not in x for x in q4_lines)
      and "[3]" in q4_out)
check("Q4 回归：条件句/已有免责声明句不改写",
      any(x.startswith("若孩子色觉正常") and "通用培训资料口径" not in x for x in q4_lines)
      and any("逐校核对当年招生章程" in x and "通用培训资料口径" not in x for x in q4_lines))
check("Q4 回归：去掉模型的「所以结论是：」断言框架",
      "所以结论是" not in q4_out and "物化必选，生物按目标院校层次决定" in q4_out, q4_out[:900])
check("Q4 回归：SOURCE 头声明仍在，句首口径在正文中",
      q4_out.index("通用培训资料（非官方）") < q4_out.index("通用培训资料口径（非官方）"))
q4_table_ans = ("| 目标 | 选科建议 | 说明 |\n| --- | --- | --- |\n"
                "| 顶尖医学院校临床医学 | 物化生 | 额外要求生物 [1] |\n"
                "| 普通院校 | 物理+化学+第三科任选 | 绝大多数专业满足报考要求 [1] |\n"
                "| 够不上顶尖 | 物化+地或政 | 同样满足多数普通院校报考要求 [1] |\n\n"
                "据老师反馈，物化是底线 [1]。")
tbl_out, tbl_info = G.finalize_answer("想学临床医学，选科必须是物化生吗？", q4_table_ans,
                                      evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
check("Q4 回归：Markdown 表格整表前加非官方口径说明",
      "下表为通用培训资料口径（非官方）" in tbl_out
      and tbl_out.index("下表为") < tbl_out.index("| 目标 |"), tbl_out[:500])
check("Q4 回归：表内行保持 Markdown 表格结构、表格内不插段落",
      all(row in tbl_out for row in q4_table_ans.split("\n")[:5])
      and "| 顶尖医学院校临床医学 | 物化生 | 额外要求生物 [1] |\n| 普通院校" in tbl_out
      and tbl_info["training_claims"] >= 2, (tbl_info, tbl_out[-360:]))
q4_more_ans = ("- 生物没选也能报多数院校的临床医学，但目标院校层次越高，生物越不可少 [1]。\n"
               "- 选科：若目标临床医学，建议物理、化学必选；是否加生物，按目标院校层次定——"
               "冲顶尖医学院就选物化生，分数段定位在普通院校，物化加地理或政治同样满足多数普通院校的报考要求 [1]。")
more_out, more_info = G.finalize_answer("想学临床医学，选科必须是物化生吗？", q4_more_ans,
                                       evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
_more_lines = [x for x in more_out.split("\n") if x.strip().startswith("-")]
check("Q4 回归：也能报/层次越高越不可少等断言同样标培训口径",
      len(_more_lines) == 2 and all("通用培训资料口径（非官方）" in x for x in _more_lines)
      and more_info["training_claims"] == 2, (more_info, more_out))
q4_change = ("中医学类、中西医结合类的选科要求正在调整，2025—2027 年多省中医药高校陆续改为"
             "物理、历史均可、化学或生物二选一；孩子 2028 年高考，以报考当年各校公布的要求为准 [1]。")
change_out, change_info = G.finalize_answer("想学中医学，选科有什么要求？", q4_change,
                                           evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
check("Q4 回归：选科要求调整/改为均可二选一 带培训引用时也标口径",
      change_info["training_claims"] == 1
      and "通用培训资料口径（非官方）" in change_out, (change_info, change_out[:500]))
q4_more2 = ("所以对您家孩子来说，选科组合就是「物理+化学+第三科」，第三科选生物最稳，"
             "选地理或政治也能报多数普通院校的临床医学 [1]。\n"
             "护理学类、药事管理的要求松一档，化学、生物至少选考 1 门即可 [1]，但同样要先核对体检结论是否受限。")
more2_out, more2_info = G.finalize_answer("色弱的话，临床医学方向还能怎么选？", q4_more2,
                                         evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
_more2_lines = [x for x in more2_out.splitlines() if "通用培训资料口径（非官方）" in x]
check("Q4 回归：物化+地政也能报多数院校 / 化学或生物至少选考1门 等建议也标口径",
      more2_info["training_claims"] == 2 and len(_more2_lines) == 2
      and all("通用培训资料口径（非官方）" in x for x in _more2_lines), (more2_info, more2_out))
q4_soft_table = ("| 档位 | 选科要求 | 适用院校 |\n| --- | --- | --- |\n"
                 "| 基础门槛 | 物理 + 化学 | 多数院校的临床医学 |\n"
                 "| 更严一档 | 物理 + 化学 + 生物 | 顶尖医学院校的临床医学，通常三科齐全 |\n")
st_out, st_info = G.finalize_answer("临床医学的选科门槛分几档？", q4_soft_table,
                                    evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
check("Q4 回归：无断言动词但表头/档位是选科要求的表也加整表口径说明",
      st_info["training_claims"] == 1 and "下表为通用培训资料口径（非官方）" in st_out
      and st_out.index("下表为") < st_out.index("| 档位 |"), (st_info, st_out[:500]))
off_table = ("| 院校 | 选科要求 |\n| --- | --- |\n"
             "| 某校 | 物理、化学必选 [3] |\n")
off_out, off_info = G.finalize_answer("某校的选科要求是什么？", off_table,
                                      evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
check("Q4 回归：带官方引用的表不被标成培训口径",
      off_info["training_claims"] == 0 and "下表为通用培训资料" not in off_out, (off_info, off_out[:300]))
generic_out, generic_info = G.finalize_answer(
    "选科有什么影响？",
    "选科直接决定你能报哪些专业：目标专业如果有选科要求，高中不选对应科目，高考就报不了这个专业。",
    evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
check("Q4 回归：能报哪些专业等泛化提醒句不误标培训口径",
      generic_info["training_claims"] == 0 and "通用培训资料口径（非官方）" not in generic_out,
      (generic_info, generic_out[:400]))
_self_claim = "所以对您家孩子来说，物理、化学这两门是必须占掉的两个名额，第三门选生物还是地理、政治，取决于目标院校层次。"
self_out, self_info = G.finalize_answer("想学临床医学，选科怎么选？", _self_claim,
                                         evidence=train_evs, audit={"mode": "3+3"}, today=TODAY)
check("Q4 回归：个人化结论「物理、化学这两门是必须」也标培训口径",
      self_info["training_claims"] == 1 and "通用培训资料口径（非官方），仅供参考、非确定结论" in self_out
      and self_out.index("通用培训资料口径（非官方）") < self_out.index("所以对您家孩子来说"),
      (self_info, self_out[:500]))

print("\n── 6. W-14 官方缺口结构化 / 高风险兜底 ──")
pk = {"mode": "model", "answerable": "partial", "ans_missing": "具体建议", "official_gap": "time"}
got = server._partial_official_gap(pk, "普通问题")
check("W-14 结构化 official_gap=time 直接触发", bool(got) and "时间节点" in got, got)
pk_none = {"mode": "model", "answerable": "partial", "ans_missing": "中等生选科策略与成绩适配建议",
           "official_gap": "none"}
check("W-14 普通策略类缺项不触发", server._partial_official_gap(pk_none, "中等生怎么选科") == "")
pk_hr = {"mode": "model", "answerable": "partial", "ans_missing": "各专业的限制清单", "official_gap": "none"}
check("W-14 高风险确定性兜底：色弱 + 专业限制（关键词表漏项也触发）",
      bool(server._partial_official_gap(pk_hr, "孩子色弱，哪些专业不能报？")))
check("W-14 同缺项普通学习规划题不误触",
      server._partial_official_gap(pk_hr, "高一每天怎么安排学习时间？") == "")
pk_rule = dict(pk, mode="rule")
check("W-14 只认模型挑证（mode=rule 不触发）", server._partial_official_gap(pk_rule, "普通问题") == "")

print("\n── 7. W-15 官方层覆盖校验 ──")
MISS = "官方选科报名时间节点"
off_full = {"title": "北京市教育委员会关于做好高考选科报名工作的通知",
            "content": "高考选科报名时间安排：报名时间为11月1日至7日。", "tier": "official", "official": True}
off_time = {"title": "2027年高考报名时间安排", "content": "报名时间为2026年11月1日至7日。",
            "tier": "official", "official": True}
nonoff = {"title": "北京市教育委员会关于选科报名工作的通知",
          "content": "选科报名时间安排：报名时间为11月1日至7日。", "tier": "unknown"}
check("W-15 官方层同时覆盖 选科+报名时间 → True", server._web_gap_filled(MISS, [off_full]) is True)
check("W-15 只有非官方（tier=unknown）不算补上 → False", server._web_gap_filled(MISS, [nonoff]) is False)
check("W-15 官方=0 → False（必记 W-15）", server._web_gap_filled(MISS, []) is False)
check("W-15 官方句仅时间锚点不同时含选科 → False", server._web_gap_filled(MISS, [off_time]) is False)
MISS5 = "体检结论与专业受限的对应细则"
off_body = {"title": "普通高等学校招生体检工作指导意见",
            "content": "患有色弱，有关专业可不予录取；色盲不宜就读部分专业。",
            "tier": "official", "official": True}
off_vague = {"title": "普通高等学校招生体检工作指导意见",
             "content": "高校可结合专业培养要求提出身体条件建议。",
             "tier": "official", "official": True}
check("W-15 体检受限：色弱+不予录取 → True", server._web_gap_filled(MISS5, [off_body]) is True)
check("W-15 只含体检主题/泛词专业 → False", server._web_gap_filled(MISS5, [off_vague]) is False)
MISS_G = "广东本省官方文件与赋分细则"
gd_ok = {"title": "广东省教育考试院关于高考赋分办法的通知", "content": "赋分细则如下。", "tier": "official"}
gd_no = {"title": "广东省教育考试院关于高考报名工作的通知", "content": "报名时间安排。", "tier": "official"}
check("W-15 未知类别：官方文本覆盖 广东+赋分 → True", server._web_gap_filled(MISS_G, [gd_ok]) is True)
check("W-15 未知类别：官方未覆盖赋分 → False", server._web_gap_filled(MISS_G, [gd_no]) is False)
check("W-15 未知类别：仅非官方覆盖 → False", server._web_gap_filled(MISS_G, [dict(gd_ok, tier="unknown", official=False)]) is False)

print("\n── 8. OpenTrim 数字开头/真结构 ──")
txt = "2028年北京高考赋分规则尚未发布，以下按2026年口径说：选考3门按全市排名分等级赋分最低40分起最高100分。"
ot = server.OpenTrim(40, rid="qc")
o = ot.feed(txt)
check("P2 数字开头 56 字首句在逗号处断句", len(txt.rstrip("。")) == 56
      and ot.fired
      and o == "2028年北京高考赋分规则尚未发布。以下按2026年口径说：选考3门按全市排名分等级赋分最低40分起最高100分。", o)
short = "2028年北京高考报名在11月进行。"
ot2 = server.OpenTrim(40, rid="qc")
check("数字开头短句不误断", ot2.feed(short) == short and not ot2.fired)
structs = ["1. 选科要看成绩，兴趣，专业。", "- 选科要看成绩，兴趣，专业。",
           "## 选科要看成绩，兴趣，专业。", "```python\nprint(1)\n```",
           "**重点：** 选科要看成绩，兴趣，专业。"]
bad_struct = []
for s in structs:
    t = server.OpenTrim(12, rid="qc")
    out_s = t.feed(s)
    if out_s != s or t.fired:
        bad_struct.append((s, out_s, t.fired))
check("P2 真列表/标题/代码块/加粗不被首句闸门误断", not bad_struct, bad_struct)

print("\n── 9. 挑证 _mode_guard ──")
items = [{"id": 1, "system_mode": "3+1+2", "training": False},
         {"id": 2, "system_mode": "3+3", "training": True}]
a1, m1, d1 = R._mode_guard(items, "3+3", "full", "")
check("异制度 + 同制度培训 → 不足以 full，降 partial 并写缺项",
      d1 is True and a1 == "partial" and "缺同制度本地依据" in m1, (a1, m1, d1))
a2, m2, d2 = R._mode_guard([{"id": 3, "system_mode": "3+3", "training": True}], "3+3", "full", "")
check("同制度培训仍不独立支撑 full", d2 is True and a2 == "partial")
a3, m3, d3 = R._mode_guard(items + [{"id": 4, "system_mode": "3+3", "training": False}], "3+3", "full", "")
check("存在同制度非培训证据 → full 保持", d3 is False and a3 == "full" and m3 == "")
a4, m4, d4 = R._mode_guard(items + [{"id": 4, "system_mode": "3+3", "training": False}], None, "full", "")
check("无目标制度 → 不降级", d4 is False and a4 == "full")

print("\n" + ("✅ ADR-0100 回归 %d 项全部通过" % len(OK) if not FAIL else
                 "❌ ADR-0100 失败 %d/%d 项：%s" % (len(FAIL), len(OK) + len(FAIL), "、".join(FAIL))))
sys.exit(1 if FAIL else 0)
