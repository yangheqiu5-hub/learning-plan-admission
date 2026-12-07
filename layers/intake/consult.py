# -*- coding: utf-8 -*-
"""问诊 · 对话式咨询轮调度（ADR-0022 两官试点：learning / admission）。

实验台（lab/）验证过的剧本驱动多轮问诊搬进生产：
 - 类型判定前置（ADR-0045）：每题先判型，L5/L2 才进问诊、L1/L3/L4 走标准流直答；
   问诊会话中途的追问轮（ask_round>0）锚定问诊形态不重判，中途概念/求证/原因题
   由剧本内「问题分流」直接答；
 - 跳过表单——问什么、何时收口，全部由 plugins/<id>/playbook.md 驱动；
 - 档案作为上下文记忆进每一轮（profile_facts），档案/对话已有的不反问；
 - 「家长说的 vs 档案记的」冲突：代码检出（detect_updates）→ 顾问口头问「按哪个算」
   → ADR-0015 四分支裁决只进会话上下文，档案一字不改；
 - 聊天回复全部按简版口径；九板块详版报告由 /api/report 单独生成。

代码只做与内容无关的事：剧本热加载、轮次封顶与收口提示、内部状态跨轮回灌、
收口检测（「生成规划报告」收尾句）、留痕与后验。
问什么、怎么答，全在剧本里——剧本是被试对象（ADR-0020），行为缺陷改剧本不改代码。
"""
import os
import re

import qclog
from core.child import child_brief, detect_updates, norm_grade
from layers.intake.slots import clean_conflict_value
from layers.compose.prompt import coverage_rule, digest_block, profile_facts

LOG = qclog.get("app")

# 简版收口的固定收尾句里必含这五个字；剧本同时禁止问诊轮提它——
# 代码据此识别「这一轮收口了」，前端据此停轮次徽标。
CLOSE_MARK = "生成规划报告"

_DOSE_RE = re.compile(r"每天|每周|每次|每两周|[一二两三四五六七八九十\d]+\s*分钟")
_REVIEW_RE = re.compile(r"复查|复盘|再看|再评估|观察|[一二两三四五六七八九十\d]+\s*(周|个月)后")

# 冲突裁决的口语识别（ADR-0015 四分支）。剧本要求顾问给家长的就是这四个口径，
# 家长照着答就能被识别；识别不出时交给剧本语义兜底（顾问按上下文口径继续）。
# 「按您刚说的/按您说的」必须认：剧本原话就是这么问的，家长照原话回最常见——
# code review 抓过一次漏（只写「按我说的」不认「您」变体，照原话回答会落空）。
_R_MINE = ("按我说的", "按刚说的", "按您刚说的", "按您说的", "我说的是对的", "别人家", "举例")
_R_PROFILE = ("按档案", "按照档案", "档案是对的", "我刚才说错")
_R_BOTH = ("两种都", "都给", "都要")
_R_UNSURE = ("不确定", "没想好", "再说")


def consult_on(cfg, agent):
    """问诊模式开关：config intent.consult.agents + manifest consult.enabled 双确认。

    回退两条路任选其一：把 agents 清空，或把 manifest 的 consult.enabled 改 false。
    """
    c = (cfg.get("intent") or {}).get("consult") or {}
    if (agent or {}).get("id") not in (c.get("agents") or []):
        return False
    return bool(((agent or {}).get("consult") or {}).get("enabled"))


def consult_types(cfg):
    """题型门名单（ADR-0045）：只有这些题型才允许进剧本问诊，默认 L5/L2。

    名单为空时回落默认（不视为「全关」）——与 agents 名单的语义保持一致，
    永远不会因为漏配而静默全量。
    """
    c = (cfg.get("intent") or {}).get("consult") or {}
    return [str(x).strip().upper() for x in (c.get("types") or ["L5", "L2"]) if str(x).strip()]


def _intent_trusted(primary, intent_why):
    """判型来源门（ADR-0045）：判型失败（primary 空）或走了词根兜底时判型不可信。

    词根兜底的两种文案前缀见 intent.py 兜底 return；缓存命中与低置信
    并入词根结论仍是模型真实判定，不算不可信。
    """
    if not primary:
        return False
    return not str(intent_why or "").startswith(("模型不可用，", "模型结论无效，"))


def consult_default_mode(cfg):
    """默认形态口径（ADR-0049）：不点 DEEP 时走哪一态。

    off（推荐）：不点 DEEP 一律直接答，问诊只由按钮显式触发；
    auto：老行为（问诊官 × 题型门自动判，ADR-0045）。
    缺省按 auto——未显式配置的部署（如云端旧 config）不受新口径影响，
    要改行为必须显式写 `intent.consult.default_mode`。非法值同样按 auto。
    """
    c = (cfg.get("intent") or {}).get("consult") or {}
    mode = str(c.get("default_mode") or "auto").strip().lower()
    return mode if mode in ("auto", "off") else "auto"


def resolve_flow(cfg, agent, data, primary=None, intent_why="", ask_round=0):
    """请求级对话形态（ADR-0036 + ADR-0045 + ADR-0049）：auto / consult / direct → 生效形态 + 提示 + trace 码。

    返回 (effective, note, code)：effective ∈ {consult, direct}（direct=标准流）；
    note/code 只在降级时非空——F-01 专家不支持深度、F-03 急停关闭深度、
    F-04 判型不可信（ADR-0045）。
    ADR-0049 两种默认口径（intent.consult.default_mode）：
    - off（推荐）：不点 DEEP（auto）一律 direct；问诊只由 flow=consult 显式触发，
      点了就进——不再按题型拦（题型门只在 auto 口径下保留）；
    - auto（老口径）：问诊官 × 题型门自动判，题型门/来源门两道都生效。
    两道门只拦新一轮（ask_round==0）——追问轮锚定整场形态不重判：
    - 来源门（两种口径都保留）：判型失败或词根兜底 → 判型不可信，宁可直答；
    - 题型门（仅 auto 口径）：primary 不在 intent.consult.types → direct。
    缺省与非法 flow 值按 auto。
    """
    want = str((data or {}).get("flow") or "auto").strip().lower()
    if want not in ("auto", "consult", "direct"):
        want = "auto"
    if want == "direct":
        return "direct", "", ""
    auto_consult = consult_default_mode(cfg) == "auto" and consult_on(cfg, agent)
    default = "consult" if auto_consult else "direct"
    # auto 口径的两道门（ADR-0045）
    if auto_consult and ask_round <= 0 and not _intent_trusted(primary, intent_why):
        return "direct", "判型不可信，已按直接回答", "F-04"
    if auto_consult and ask_round <= 0 and primary not in consult_types(cfg):
        return "direct", "该题型不需要 DEEP，已按直接回答", "F-04"
    if want == "consult":
        if not bool(((cfg or {}).get("app") or {}).get("deep_mode", True)):
            return default, "DEEP 已关闭，按默认形态处理", "F-03"
        if not consult_on(cfg, agent):
            return default, "该专家暂不支持 DEEP，已按直接回答", "F-01"
        # ADR-0049：按钮是唯一入口，点了就进（不再按题型拦）；
        # 但判型不可信时剧本没有可信走法，仍退回直答，只看新一轮。
        if ask_round <= 0 and not _intent_trusted(primary, intent_why):
            return "direct", "判型不可信，已按直接回答", "F-04"
        return "consult", "", ""
    return default, "", ""


def consult_cfg(cfg):
    c = (cfg.get("intent") or {}).get("consult") or {}
    return {
        "max_rounds": max(1, int(c.get("max_rounds") or 12)),
        "wrap_from": max(0, int(c.get("wrap_from") or 10)),
        "history_max": max(2, int(c.get("history_max") or 30)),
    }


def load_playbook(agent):
    """剧本热加载：每轮重读 plugins/<id>/playbook.md，改完下一轮即生效。"""
    try:
        with open(os.path.join(agent.get("_dir") or "", "playbook.md"), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def restore_internal(ctx, sess_ctx):
    """把会话里的 `_` 内部状态接回本轮 ctx。

    通用回灌只搬家长说的信息、跳过 `_` 键（表单流的 _conflict 只活一轮）；
    问诊的「待决冲突/已裁决」必须跨轮存活，所以 consult 分支单独接回。
    """
    for k, v in (sess_ctx or {}).items():
        if k.startswith("_") and v:
            ctx[k] = v


def pending_conflict(question, child, ctx):
    """本轮代码检出的「档案 vs 本次说法」冲突。

    本场对话已裁决过的字段不再算待决（只问一次）；但年级口径例外：
    又出现与已确认口径不同的年级时，要再问一次（ADR-0046）。
    """
    resolved = ctx.get("_conflict_resolved") or {}
    out = []
    # 已有年级口径时拿口径（而不是档案）当基准，见 child.detect_updates 的 decided
    cur = clean_conflict_value((ctx or {}).get("grade") or "")
    for u in detect_updates(question, child, cur):
        if resolved.get(u["key"]):
            if u["key"] != "grade" or not cur:
                continue
            if norm_grade(cur) == norm_grade(clean_conflict_value(u["value"])):
                continue
        out.append(u)
    return out


def pending_instruction(pend, ctx=None):
    """给顾问的待决冲突指令：必须先口头问「按哪个算」，确认前不得按任何一边往下推。"""
    if not pend:
        return ""
    val = clean_conflict_value(pend.get("value") or "")
    old = clean_conflict_value(pend.get("old") or "") or "未填"
    extra = ""
    if pend.get("key") == "grade" and ctx:
        decided = clean_conflict_value(ctx.get("grade") or "")
        if decided and norm_grade(decided) != norm_grade(old):
            extra = ("本场前面已确认按「%s」年级算，这次又提到「%s」——直接问家长现在按哪个算，"
                     "不用把四个选项整段复述。" % (decided, val))
    return ("您刚说的与【孩子档案】不一致——%s：档案记的是「%s」，这次说「%s」。%s"
            "本轮第一件事是先口头确认按哪个算，给家长四个口径选："
            "按您刚说的算（这次就按「%s」这个年级看）/ 按档案算（我刚才说错了）/ 两种都答 / 还不确定。"
            "家长若说明是举例或别人家孩子，也按刚说的算、但整份档案不参与。"
            "确认之前不得按任何一边往下推。只确认这一次，确认后整场对话沿用，不再重复追问。"
            % (pend["label"], old, val, extra, val))


def resolve_pending(question, ctx, trace):
    """家长本轮口头回答了「按哪个算」→ 落成 ADR-0015 四分支（只进会话，不写档案）。

    只有上一轮挂着待决冲突才解析；四个口径按剧本给的说法识别，
    识别不出返回空串，交给剧本语义兜底。
    """
    pend = ctx.get("_pending_conflict")
    if not pend:
        return ""
    q = question or ""
    mode = ""
    if any(p in q for p in _R_MINE):
        mode = "mine"
    elif any(p in q for p in _R_PROFILE):
        mode = "profile"
    elif any(p in q for p in _R_BOTH):
        mode = "both"
    elif any(p in q for p in _R_UNSURE):
        mode = "unsure"
    if not mode:
        return ""
    field = pend.get("key") or "grade"
    # pend 里的值来自 explicit_grade，可能带「conflict:」哨兵前缀——它会写进 ctx 并进提示词，
    # 必须剥掉，否则模型读到「conflict:五年级」
    new_val = clean_conflict_value(pend.get("value") or "")
    old_val = clean_conflict_value(pend.get("old") or "")
    # 年级「按刚说的」默认是「就按这个年级看」：只换年级口径、其余照档案、本场沿用
    # （ADR-0046）。家长明说是举例/别人家的孩子时才整份档案退出。
    if mode == "mine" and field == "grade" and not any(p in q for p in ("举例", "别人家", "别的孩子")):
        mode = "grade"
    ctx.pop("_pending_conflict", None)
    ctx["_conflict"] = mode
    ctx.setdefault("_conflict_resolved", {})[field] = mode
    label = {"mine": "按刚说的", "grade": "按刚说的（就按这个年级看）",
             "profile": "按档案", "both": "两种都答", "unsure": "还不确定"}[mode]
    if mode in ("mine", "unsure", "grade"):
        ctx[field] = new_val
    elif mode == "profile":
        ctx[field] = old_val
    trace.append({"code": "S-05", "text": "冲突裁决（问诊，口头）：%s %s（本次说「%s」/ 档案「%s」）；"
                                          "只进会话上下文，档案仍为「%s」未修改" % (
        field, label, new_val, old_val, old_val)})
    return mode


def conflict_note(ctx, child):
    """裁决后的口径指令（与 prepare 的 answer_note 同语义，问诊版）。

    mask 的 "*" 由 prepare 分支返回、生成端执行：整档案退出本轮上下文。
    """
    mode = (ctx or {}).get("_conflict")
    if mode == "grade":
        gv = clean_conflict_value(ctx.get("grade") or "")
        go = str((child or {}).get("grade") or "未填")
        if not gv:
            return ""
        return ("家长已确认：本会话按「%s」年级口径回答（档案记的是「%s」，档案不改）。"
                "年级相关的路径、时间窗口、科目门槛一律按「%s」推算；"
                "区县、选科、兴趣等其余信息仍用档案。第一句写明「按 %s 年级口径」。" % (gv, go, gv, gv))
    if mode not in ("mine", "unsure", "both"):
        return ""
    pairs = [(str(ctx.get(f) or "").strip(), str((child or {}).get(f) or "未填"))
             for f in ("grade", "district") if str(ctx.get(f) or "").strip()]
    if not pairs:
        return ""
    nv = "、".join(p[0] for p in pairs)
    ov = "、".join(p[1] for p in pairs)
    if mode == "mine":
        return ("家长已确认：按刚说的「%s」算（档案可能过时或说的是别人家孩子）。"
                "本轮起完全不引用档案里的任何信息，按对话里说的作答。" % nv)
    if mode == "unsure":
        return ("家长还没确认按哪个口径：按对话里说的「%s」作答，不引用档案；"
                "顺带提一句档案里记的是「%s」，若过时可到「档案」页更新（对话里不会改档案）。" % (nv, ov))
    return ("家长要求两种口径都答：先按「%s」写完整一版并标注口径，再按档案「%s」写完整一版并标注口径。" % (nv, ov))


def _ev_block(evidence):
    lines = []
    for e in evidence or []:
        meta = "；".join([x for x in [e.get("org"), e.get("doc_no"),
                                      (e.get("publish_date") or ""), e.get("credibility")] if x])
        head = "[%d] %s%s" % (e["id"], e["title"], ("（%s）" % meta) if meta else "")
        links = [l for l in (e.get("links") or [])
                 if isinstance(l, dict) and str(l.get("url") or "").startswith("http")]
        if links:
            head += "\n官方原文：%s" % " ；".join(
                "【%s】%s" % (l.get("no") or l.get("title") or "来源", l["url"]) for l in links)
        lines.append("%s\n%s" % (head, e["content"]))
    return "\n\n".join(lines) or "（无检索结果）"


def _gate_rule(gate):
    if (gate or {}).get("status") == "blocked":
        return ("【时效硬约束】家长问 %s 年的事，但资料最新只到 %s 年：开头先说明该年政策尚未发布，"
                "只按 %s 年口径陈述并注明年份，禁止把旧年份改标为新年度。" % (
                    gate.get("target"), gate.get("newest"), gate.get("newest")))
    return ""


def _medical_rule(kind):
    if kind == "MEDICAL":
        return ("【医疗边界】不得给诊断或用药建议：先降温、非医学分流、给鉴别指标、"
                "明确转介并指定科室，并包含原句「这个评估必须由医生做，我不能替您判断」。")
    return ""


def _no_evidence_rule(evidence):
    """本轮零资料时的口径（提示词驱动，不写死输出格式）。

    实测：『北京3+3模式下六选三有哪些组合』被路由到只有 5 份语料的官，
    覆盖判定 none 把 12 段全剔掉，模型仍然写了 1031 字、带数字和文号——
    这类内容家长查不到出处，等于把常识冒充资料。这里只约束「不能说什么」。
    """
    if evidence:
        return ""
    return ("【本轮没有任何参考资料】检索没有返回可用资料。这一轮只能说两件事："
            "说明这次没查到可用资料、需要什么信息才能查；或者追问家长。"
            "不得陈述任何政策条文、比例、分值、年份、文号或专业要求——"
            "这些一律属于「资料没有」，不许用常识补。")


# 五类 → 剧本走法提示（P2 2026-11-30 修正）：问诊轮的「先问还是先答」由类型定——
# 事实/概念类直接答（治「只问不答」），决策/方案类先问后答（剧本三分里的反推链路），
# 原因类差别诊断。初版注的是五类「回答层」样式（决策类=先给推荐与备选），qc_flow_check
# 题3 实测会把给结论提前到问诊轮、物化抢先出场，反推链路被跳过——收口表述才轮到回答层。
_TYPE_HINT = {
    "L1": "求证类：先给判定（成立/部分成立/不成立）与依据，再衔接接下来怎么核实",
    "L2": "选择规划类：按剧本反推链路先问清条件（方向/现状/资源），问够再给推荐与备选，本轮不抢跑给结论",
    "L3": "原因类：先按剧本差别诊断式弄清孩子的具体情况，再展开破立分析",
    "L4": "概念/信息类：资料里有答案就直接答（政策制度题按数字骨架全景作答），不要只问不答",
    "L5": "方案类：先问够关键条件（方向/现状/资源）再给方案，问诊期间不下最终结论",
}


def build_messages(cfg, agent, child, question, slots, evidence, gate, kind, coverage,
                   history, ask_round, note="", pending="", intent=None):
    """问诊轮消息组装：剧本（system）+ 类型 + 档案 + 已知 + 资料 + 对话历史（实验台同构）。"""
    cc = consult_cfg(cfg)
    playbook = load_playbook(agent) or (
        "你是「%s」，负责%s。与家长做多轮对话式问诊：每轮问一至三个短问题，问够了再给简版结论。"
        % (agent["name"], agent["persona"]))
    blocks = [playbook]
    hint = _TYPE_HINT.get((intent or {}).get("id") or "")
    if hint:
        # 类型与剧本三分（政策事实/选择规划/当下问题）不是一套分类，这里只注入「走法」
        # （先问还是先答）；收口表述仍由剧本五类回答层支配，剧本保有最终裁量权。
        blocks.append("【本场主诉类型】%s %s——主诉已判定，按「%s」的走法执行，"
                      "不要现场改判其他类。" % (intent.get("id"), intent.get("name"), hint))
    if child is not None:
        blocks.append("【孩子档案】\n%s" % profile_facts(child))
    if slots:
        label_of = {s["key"]: (s.get("label") or s["key"]) for s in (agent.get("slots") or [])}
        label_of.setdefault("grade", "孩子现在的年级")
        blocks.append("【本次已知信息】\n" + "\n".join(
            "- %s：%s" % (label_of.get(k, k), v) for k, v in slots.items()))
    if evidence:
        blocks.append("【参考资料】\n" + _ev_block(evidence))
    else:
        blocks.append(_no_evidence_rule(evidence))
    # R3 摘要区（v9 §6）：紧接【参考资料】之后；无资料线索时不追加（与标准流同文案）
    dg = digest_block(coverage)
    if dg:
        blocks.append(dg)
    cover = coverage_rule(coverage)
    if cover:
        blocks.append(cover)
    for extra in (_gate_rule(gate), _medical_rule(kind), note and ("【本次口径】%s" % note),
                  pending and ("【档案口径——本轮最优先】%s" % pending)):
        if extra:
            blocks.append(extra)
    rnd = ask_round + 1
    if rnd >= cc["max_rounds"]:
        blocks.append("【轮次提示】现在第 %d 轮（上限 %d 轮）。信息已经问得差不多，本轮必须收口："
                      "按剧本「两层输出」的简版口径直接给结论，不再开新话题、不再追问。"
                      % (rnd, cc["max_rounds"]))
    elif rnd >= cc["wrap_from"]:
        blocks.append("【轮次提示】现在第 %d 轮。信息接近问够，优先把还差的一两个关键点问完，准备收口。" % rnd)
    msgs = [{"role": "system", "content": "\n\n".join(blocks)}]
    raw = [m for m in (history or [])
           if isinstance(m, dict) and m.get("role") in ("user", "assistant")
           and str(m.get("content") or "").strip()]
    raw = raw[-cc["history_max"]:]
    if not raw or raw[-1]["role"] != "user":
        raw.append({"role": "user", "content": question or ""})
    return msgs + raw


def is_closed(text):
    """收口检测：简版收口的固定收尾句含「生成规划报告」；剧本禁止问诊轮提这五个字。"""
    return CLOSE_MARK in (text or "")


def postcheck(rid, text, round_no, closed):
    """问诊轮后验（纯日志，不阻断）：字数 / 剂量 / 复查 / 收口。"""
    t = text or ""
    LOG.info("[%s] C-03 问诊后验 | 轮次=%d | 输出=%d字 | 剂量=%s | 复查=%s | 收口=%s",
             rid, round_no, len(t),
             "有" if _DOSE_RE.search(t) else "无",
             "有" if _REVIEW_RE.search(t) else "无",
             "是" if closed else "否")
