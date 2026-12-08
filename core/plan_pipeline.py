# -*- coding: utf-8 -*-
"""详细规划生成流水线（ADR-0055 D12-D14）。

生成顺序：DSH headless（可选、门控）→ 本地 OpenAI 兼容链路；两版都过
plan_check，不过就带 failed_items 重写一次，仍不过则出确定性缺口版。
这里不碰 HTTP/SSE，只负责「拿到一版能过验收的 Markdown」。
"""
from core import dsh_planner, plan_check
from core.llm import llm_complete

LOG_DP10 = "详细规划：DSH 已启用但不可用（缺 dsh 或缺凭据），回退本地链路"


def _dsh_prompt(messages):
    parts = []
    for m in messages or []:
        role = str(m.get("role") or "")
        content = str(m.get("content") or "")
        if role == "system":
            parts.append("【系统约束】\n" + content)
        elif role == "user":
            parts.append("【家长问题】\n" + content)
    return ("\n\n".join(parts) +
            "\n\n只输出最终给家长的 Markdown 答案，不要输出思考过程，不要调用工具，"
            "不要写「先说明一点」。")


def _check(text, brief, evidence, entries):
    return plan_check.check(text, brief, evidence=evidence, entries=entries)


def _local(cfg, messages, max_tokens, timeout):
    return llm_complete(cfg, messages, max_tokens=max_tokens,
                        temperature=0.4, timeout=timeout)


def generate(cfg, rid, messages, brief, evidence=None, entries=None):
    """返回 {text, ok, gap, engine, result}；text 一定非空。"""
    dp = ((cfg or {}).get("intent") or {}).get("deep_plan") or {}
    max_tokens = max(1200, int(dp.get("max_tokens") or 2600))
    timeout = max(30, int(dp.get("timeout") or 120))
    entries = entries if entries is not None else (brief or {}).get("curriculum") or []
    check_cfg = dp.get("check") or {}
    check_on = bool(check_cfg.get("enabled", True))
    max_retry = max(0, min(1, int(check_cfg.get("max_retry", 1) or 0)))

    def accepted(text, engine):
        if check_on:
            # 先删礼貌尾巴再校验：模板套话不是建议，删掉不改变正文判断。
            text, _dropped = plan_check.purge_template(text)
        if not check_on:
            res = {"ok": True, "failed": [], "metrics": {"check": "disabled"}}
        else:
            res = _check(text, brief, evidence, entries)
        if res.get("ok"):
            return {"text": text, "ok": True, "gap": False,
                    "engine": engine, "result": res}
        return None

    # 1) DSH 只作为可选上游：有用就用，失败不阻塞，必须回退本地。
    #    没过验收先让 DSH 自己按 failed_items 重写一次——同引擎重写比换本地模型
    #    更容易保住「章节/知识点」密度，本地只作为最后的兜底。
    if dsh_planner.available(cfg):
        base_prompt = _dsh_prompt(messages)
        try:
            text = dsh_planner.generate(base_prompt, cfg, rid=rid)
            got = accepted(text, "dsh")
            if got:
                return got
            res_dsh = _check(text, brief, evidence, entries)
            if not res_dsh.get("ok"):
                dsh_planner.LOG.info("[%s] DP-14 DSH 版未过校验 | %s", rid,
                                     "；".join(res_dsh.get("failed") or []))
            for _attempt in range(max_retry):
                retry_prompt = base_prompt + chr(10) + chr(10) + plan_check.retry_note(res_dsh)
                text2 = dsh_planner.generate(retry_prompt, cfg, rid=rid)
                got = accepted(text2, "dsh-retry")
                if got:
                    return got
                res_dsh = _check(text2, brief, evidence, entries)
        except Exception as exc:
            dsh_planner.LOG.warning("[%s] DP-11 DSH 失败，回退本地：%s", rid, exc)
    elif ((dp.get("dsh") or {}).get("enabled")):
        dsh_planner.LOG.info("[%s] DP-10 %s", rid, LOG_DP10)

    # 2) 本地首版
    try:
        text = _local(cfg, messages, max_tokens, timeout)
    except Exception as exc:
        return {"text": "", "ok": False, "gap": True, "engine": "local",
                "result": {"ok": False, "failed": ["模型调用失败：%s" % exc], "metrics": {}}}
    got = accepted(text, "local")
    if got:
        return got
    res = _check(text, brief, evidence, entries)

    # 3) 带失败项重写（check.max_retry 控制次数，默认一次，防止无限循环）
    for _attempt in range(max_retry):
        retry_messages = list(messages or []) + [{
            "role": "system",
            "content": plan_check.retry_note(res),
        }]
        try:
            text2 = _local(cfg, retry_messages, max_tokens, timeout)
            got = accepted(text2, "local-retry")
            if got:
                return got
            res = _check(text2, brief, evidence, entries)
        except Exception as exc:
            dsh_planner.LOG.warning("[%s] DP-12 重写失败：%s", rid, exc)
            break

    # 4) 本地链路走完还不过：再给适配器一次机会（ADR-0055 D11 结构化 adapter_note）。
    #    适配器不生成正文，只产出确定性动作表；仍不过才出缺口版，不把通用答案冒充针对性答案。
    try:
        gat = plan_check.gap_action(brief, entries, evidence)
        if not gat and (brief or {}).get("kind") == "age":
            gat = plan_check.age_action(brief, evidence)
        if gat:
            res2 = _check(gat, brief, evidence, entries)
            if res2.get("ok"):
                return {"text": gat, "ok": True, "gap": False,
                        "engine": "adapter", "result": res2}
    except Exception as exc:  # 适配器出错不能影响主链路
        dsh_planner.LOG.warning("[%s] DP-13 适配器失败：%s", rid, exc)

    # 5) 二次失败：确定性缺口版，至少给出本周可执行动作。
    gap = plan_check.gap_version(brief, entries, evidence, res)
    return {"text": gap, "ok": False, "gap": True, "engine": "gap", "result": res}
