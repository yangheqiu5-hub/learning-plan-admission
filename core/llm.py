# -*- coding: utf-8 -*-
"""模型调用：主备切换、熔断、流式首字超时、调度专用模型。

这一层只认 llm 配置字典，不认业务。任何业务模块要调模型都走这里，
换模型、加熔断、改超时只需要动这一个文件。
"""
import json
import time
import urllib.request

import qclog

LOG = qclog.get("app")

LLM_STATE = {"main_fail": 0, "cooldown_until": 0.0, "last_used": "main"}


LLM_COOLDOWN = 300


LLM_FAIL_THRESHOLD = 2


LLM_DEFAULT_TIMEOUT = 180


def _timeout_of(llm):
    """llm.timeout 允许缺省或写成 null；null 直接交给 urlopen 等于永不超时。"""
    return llm.get("timeout") or LLM_DEFAULT_TIMEOUT


def _reset_breaker_after_cooldown():
    """冷却到期后清空主模型失败计数。

    不清零的话，冷却结束后主模型只要再失败一次（计数从 2 变 3）
    就会立刻重新熔断，等于永久雪藏主模型。
    """
    until = LLM_STATE.get("cooldown_until", 0)
    if until and time.time() >= until:
        LLM_STATE["main_fail"] = 0
        LLM_STATE["cooldown_until"] = 0.0


def _merged(llm, fb):
    """备用配置覆盖主配置里同名字段（空值不覆盖）。"""
    out = dict(llm)
    for k, v in (fb or {}).items():
        if v not in (None, "", {}):
            out[k] = v
    out["enabled"] = True
    return out


def llm_candidates(cfg):
    """按优先级返回可用模型：[("main"|"fallback", 配置 dict)]"""
    llm = cfg.get("llm") or {}
    if not llm.get("enabled"):
        # llm.enabled 是总开关；关掉即整体走模拟，不看备用
        return []
    _reset_breaker_after_cooldown()
    fb = llm.get("fallback") or {}
    main_ok = bool(llm.get("api_key") and llm.get("base_url") and llm.get("model"))
    # 备用只写 model 也要能生效：地址/密钥允许继承主配置（与 _merged 一致），
    # 否则“只换模型名”的备用配置会被误判为不可用。
    fb_ok = bool(fb.get("enabled")
                 and (fb.get("api_key") or llm.get("api_key"))
                 and (fb.get("base_url") or llm.get("base_url"))
                 and (fb.get("model") or llm.get("model")))
    cooling = time.time() < LLM_STATE.get("cooldown_until", 0)
    out = []
    if cooling and fb_ok:
        out.append(("fallback", _merged(llm, fb)))
        if main_ok:
            out.append(("main", llm))
    else:
        if main_ok:
            out.append(("main", llm))
        if fb_ok:
            out.append(("fallback", _merged(llm, fb)))
    return out


def llm_ready(cfg):
    return bool(llm_candidates(cfg))


def _label(name):
    return "主模型" if name == "main" else "备用模型"


def _mark_ok(name, model):
    if name == "main":
        LLM_STATE["main_fail"] = 0
        LLM_STATE["cooldown_until"] = 0.0
    if LLM_STATE.get("last_used") != name:
        LLM_STATE["last_used"] = name
        LOG.info("[llm] 当前使用%s：%s", _label(name), model)


def _mark_fail(name, exc, count=True):
    """记一次失败。count=False 用于同一请求内的重试：重试不该把计数翻倍，
    否则一次提问里连试两次就够触发熔断，阈值“连续失败 2 次”名不副实。"""
    LOG.warning("[llm] %s失败：%s", _label(name), exc)
    if name != "main" or not count:
        return
    LLM_STATE["main_fail"] = LLM_STATE.get("main_fail", 0) + 1
    if LLM_STATE["main_fail"] >= LLM_FAIL_THRESHOLD:
        LLM_STATE["cooldown_until"] = time.time() + LLM_COOLDOWN
        LOG.warning("[llm] 主模型连续失败 %d 次，熔断 %d 秒，期间优先使用备用模型",
                    LLM_STATE["main_fail"], LLM_COOLDOWN)


def _opener():
    """模型接口一律直连，不吃系统代理。

    2026-12-07 实测：服务进程里 urlopen 走了系统代理设置，同一台机器上
    探针进程却能连通，表现为 [WinError 10061] 目标计算机积极拒绝，
    熔断器连发 8 次后整条链路判「模型不可用」。websearch/opsview 早就
    显式关掉代理，这里对齐。"""
    opener = getattr(_opener, "_cached", None)
    if opener is None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        _opener._cached = opener
    return opener


def _post_chat(llm, messages, stream=False, max_tokens=None, temperature=None, timeout=None):
    url = llm["base_url"].rstrip("/") + "/chat/completions"
    body = {
        "model": llm["model"],
        "messages": messages,
        "temperature": llm.get("temperature", 0.5) if temperature is None else temperature,
        "max_tokens": max_tokens or llm.get("max_tokens", 2000),
        "stream": stream,
    }
    # 讯飞 spark-x2.6 是深度思考模型：默认 enabled 会先想几十秒再吐字，
    # 实测生成首字 41s，关掉（disabled）后 1.4s。思考内容也算 token，
    # 判定类请求若被思考吃光 max_tokens，正文会是空的（finish=length）。
    if llm.get("thinking"):
        body["thinking"] = {"type": llm["thinking"]}
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + llm["api_key"],
            "Accept": "text/event-stream" if stream else "application/json",
        },
        method="POST",
    )
    return _opener().open(req, timeout=timeout or _timeout_of(llm))


def _set_read_timeout(resp, seconds):
    """调整响应底层 socket 的读超时。

    urlopen 的 timeout 只管建连和单次读：连接建好后服务端可以一个字都不吐，
    for 循环会死等到 socket 超时，首字死线永远轮不到检查。首字前把读超时
    压到 first_token_timeout，拿到首字后再放宽回 llm.timeout，避免生成过程
    中的正常停顿被误杀。私有属性可能随 CPython 版本变化，取不到就放弃——
    外层仍按时间判死线。
    """
    try:
        resp.fp.raw._sock.settimeout(seconds)
    except Exception:
        pass


def _stream_once(llm, messages, first_token_timeout):
    """真正读一次流；首字超时抛 TimeoutError。

    计时必须从请求发出前开始：模型可能把几十秒全耗在建连和排队上，
    响应头回来后才开始吐字，若从 resp 拿到后才计时，超时永远不会触发。
    """
    started = time.time()
    resp = _post_chat(llm, messages, stream=True, timeout=first_token_timeout)
    got = False
    finish = None
    try:
        _set_read_timeout(resp, first_token_timeout)
        try:
            for raw in resp:
                if not got and time.time() - started > first_token_timeout:
                    raise TimeoutError("首字等待超过 %d 秒" % first_token_timeout)
                line = raw.decode("utf-8", "ignore").strip()
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    obj = json.loads(payload)
                    # 部分网关（如 mlxz）会在流末尾补一条 choices 为空的用量块，
                    # 直接取 [0] 会 IndexError 把整条流打断，必须先判空。
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content") or ""
                    # R6 监控：放开的正文字数撞上 max_tokens 会静默截断，
                    # 最后一个 chunk 的 finish_reason=length 是唯一线索（v9 §9）。
                    if choices[0].get("finish_reason"):
                        finish = choices[0]["finish_reason"]
                except Exception:
                    continue
                if piece:
                    if not got:
                        got = True
                        _set_read_timeout(resp, _timeout_of(llm))
                    yield piece
        except TimeoutError:
            # socket 读超时与上面的死线检查都归到「首字没等到」；
            # 已经吐过字的中途超时不能吞，交给上层按半截处理。
            if got:
                raise
            raise TimeoutError("首字等待超过 %d 秒" % first_token_timeout) from None
    finally:
        resp.close()
    if finish == "length":
        LOG.warning("[G-08] 流式输出被截断：finish_reason=length | 模型=%s | max_tokens=%s |"
                    " R6 监控：实测截断则把 llm.max_tokens 提到 6000（v9 §9）",
                    llm.get("model"), llm.get("max_tokens"))


def llm_stream_iter(cfg, messages, first_token_timeout=None):
    """主 → 备依次尝试；同一候选失败先原样重试一次再换下一个。

    只有「还没吐出任何字」时失败才允许重试/切换，避免半截拼接。
    deepseek 首字 2.5-10s、偶发抖动，慢可以接受，断了重试就行；
    一次失败就切备用会让 glm 悄悄接管大量回答，先重试再说。
    首字死线从 config 的 llm.first_token_timeout 读（默认 90，ADR-0059
    之前是签名里硬编码的 90 且无配置键）——思考模型挂起时家长端能等多久
    由配置决定，改配置不用改代码。
    """
    if first_token_timeout is None:
        try:
            first_token_timeout = int(((cfg or {}).get("llm") or {}).get("first_token_timeout") or 90)
        except (TypeError, ValueError):
            first_token_timeout = 90
    cands = llm_candidates(cfg)
    if not cands:
        raise RuntimeError("没有可用的模型配置（检查 llm.api_key 与 llm.fallback.api_key）")
    last = None
    produced = 0
    for name, llm in cands:
        for attempt in (1, 2):
            try:
                for piece in _stream_once(llm, messages, first_token_timeout):
                    produced += 1
                    yield piece
                _mark_ok(name, llm.get("model"))
                return
            except Exception as exc:
                if produced:
                    raise
                last = exc
                # 同一候选的两次尝试只算一次失败，避免一次提问就让主模型熔断
                _mark_fail(name, exc, count=(attempt == 2))
                LOG.warning("[G-08] %s 第 %d 次调用失败：%s", llm.get("model"), attempt,
                            str(exc)[:120])
    raise last or RuntimeError("所有模型均不可用")


def _complete_with(llm, messages, max_tokens=1200, temperature=0.3, timeout=None):
    resp = _post_chat(llm, messages, stream=False, max_tokens=max_tokens,
                      temperature=temperature, timeout=timeout)
    try:
        obj = json.loads(resp.read().decode("utf-8", "ignore"))
        # 同上：空 choices 视为空回复，交由上层兜底，不要抛异常
        choices = obj.get("choices") or []
        if not choices:
            return ""
        # R6 监控：判定/挑证类调用被 max_tokens 截断时正文半截或为空（思考吃 token），
        # finish_reason=length 留一行日志方便归因（v9 §9）。
        if (choices[0].get("finish_reason") or "") == "length":
            LOG.warning("[llm] 非流式输出被截断：finish_reason=length | 模型=%s | max_tokens=%s |"
                        " 思考吃 token 时正文会半截或为空",
                        llm.get("model"), max_tokens or llm.get("max_tokens", 2000))
        return (choices[0].get("message") or {}).get("content") or ""
    finally:
        resp.close()


def llm_complete(cfg, messages, max_tokens=1200, temperature=0.3, timeout=None):
    cands = llm_candidates(cfg)
    if not cands:
        raise RuntimeError("没有可用的模型配置")
    last = None
    for name, llm in cands:
        try:
            text = _complete_with(llm, messages, max_tokens, temperature, timeout)
            _mark_ok(name, llm.get("model"))
            return text
        except Exception as exc:
            last = exc
            _mark_fail(name, exc)
    raise last or RuntimeError("所有模型均不可用")


def _intent_model(cfg):
    """分类/追问/路由调度共用模型：deepseek（glm-4-flash 只留给 RAG）。

    慢可以接受，失败靠 retries 重试。base_url/api_key/model 按
    intent.llm → llm.fallback → llm 依次兜底，只写 intent.llm.model 也能生效；
    其余参数（temperature=0、max_tokens、thinking）固定取自 intent.llm，
    不跟随主/备回答模型的配置。
    """
    llm = cfg.get("llm") or {}
    ic = (cfg.get("intent") or {}).get("llm") or {}
    if not ic.get("enabled", True):
        return None
    fb = llm.get("fallback") or {}
    base = ic.get("base_url") or fb.get("base_url") or llm.get("base_url")
    key = ic.get("api_key") or fb.get("api_key") or llm.get("api_key")
    model = ic.get("model") or fb.get("model") or llm.get("model")
    if not (base and key and model):
        return None
    return {
        "base_url": base,
        "api_key": key,
        "model": model,
        "timeout": ic.get("timeout", 30),
        "temperature": 0,
        "max_tokens": ic.get("max_tokens", 1600),
        "thinking": ic.get("thinking"),
        "retries": int(ic.get("retries", 1)),
    }
