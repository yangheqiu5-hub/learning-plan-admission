# -*- coding: utf-8 -*-
"""
启程 · 学业规划助手 —— 本地中转服务
零第三方依赖，仅用 Python 标准库。
职责：
  1. 静态托管 index.html（同源，避免 CORS 与 key 泄漏）
  2. 转发 OpenAI 兼容接口的流式对话
  3. 代理本地 RAG 检索（可配置请求体 / 响应字段映射）
  4. 规则层：专家路由、槽位判定、时效校验闸门、依据链
  5. 档案与会话持久化（data/*.json）
未配置 llm / rag 时自动降级为 mock 模式，保证离线也能完整体验。
"""
import json
import os
import re
import shutil
import socket
import sys
import time
import threading
import urllib.error
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import qclog

ROOT = os.path.dirname(os.path.abspath(__file__))
LOG = qclog.init("app")
DATA = os.path.join(ROOT, "data")
CONFIG_PATH = os.path.join(ROOT, "config.json")
CONFIG_EXAMPLE = os.path.join(ROOT, "config.example.json")
PROFILE_PATH = os.path.join(DATA, "profile.json")
SESSION_PATH = os.path.join(DATA, "sessions.json")

os.makedirs(DATA, exist_ok=True)

FAST = os.environ.get("QC_FAST") == "1"

# ---------------------------------------------------------------- 档案总开关
# 关闭时：不读档案、不比对冲突、不把档案事实写进任何提示词。
# 判定 / 追问 / 生成只用「家长这句话 + 本次会话里已经说过的信息」。
# 档案相关代码全部保留，开关置 True 即恢复（含冲突裁决、时间轴推算）。
USE_PROFILE = False

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------- 配置与存储
def ensure_config():
    """首次运行时从模板生成 config.json（模板不含密钥）。"""
    if os.path.exists(CONFIG_PATH):
        return
    if os.path.exists(CONFIG_EXAMPLE):
        shutil.copyfile(CONFIG_EXAMPLE, CONFIG_PATH)
        print("[config] 已从 config.example.json 生成 config.json，请填入 llm.api_key 后再使用真实模型。")


def load_config():
    path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else CONFIG_EXAMPLE
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def active_child(profile):
    # 档案关闭时返回空档案：下游全是 child.get(...)，拿到空 dict 不会崩，
    # 也拿不到任何旧事实（避免测试用的「新加坡 / 香港」再漏进提示词）。
    if not USE_PROFILE:
        return {}
    kids = profile.get("children") or []
    if not kids:
        return {}
    aid = profile.get("activeId")
    for k in kids:
        if k.get("id") == aid:
            return k
    return kids[0]


def loc_of(child):
    """province/city 同名（直辖市）时去重，输出到区县级。"""
    parts = []
    for k in ("province", "city", "district"):
        v = (child.get(k) or "").strip()
        if v and v not in parts:
            parts.append(v)
    return "".join(parts)


def timeline_facts(child, grade_text=None):
    """把年级折算成关键节点年份，写进档案摘要给模型直接用。

    不写这一段，模型就会自己拿「三年级」去减高考，实测能算出「距高考 5-6 年」
    （实际 10 年）。算术是我们该做的事，不该让它猜。

    grade_text 是本轮生效年级（家长这次说的 > 档案）。家长说「现在高一」，
    时间轴就必须按高一算；按档案三年级算出来的是 2036 高考，跟问题差着六年。
    """
    i = grade_index_of(grade_text) if grade_text else None
    if i is None:
        i = grade_idx(child)
    if i is None:
        return ""
    y = time.localtime().tm_year
    marks = []
    if i <= 5:
        marks.append("%d 年小升初" % (y + 6 - i))
    if i <= 8:
        marks.append("%d 年中考" % (y + 9 - i))
    marks.append("%d 年高考（距今 %d 年）" % (y + 12 - i, 12 - i))
    return "时间轴：" + "、".join(marks)


def child_brief(child, grade_text=None):
    # 档案关闭时不对外声称任何档案信息，返回空串让调用方自然省略这一段
    if not USE_PROFILE:
        return ""
    if not child:
        return "未填写档案"
    parts = []
    if child.get("grade"):
        parts.append(child["grade"])
    loc = loc_of(child)
    if loc:
        parts.append(loc)
    tl = timeline_facts(child, grade_text)
    if tl:
        parts.append(tl)
    if child.get("name"):
        parts.insert(0, child["name"])
    return "｜".join(parts) if parts else "档案待完善"


# ---------------------------------------------------------------- 模型调用
LLM_STATE = {"main_fail": 0, "cooldown_until": 0.0, "last_used": "main"}
LLM_COOLDOWN = 300
LLM_FAIL_THRESHOLD = 2


def _merged(llm, fb):
    """备用配置覆盖主配置里同名字段（空值不覆盖）。

    主配置优先，fallback 里不为空/None/{} 的字段才会覆盖进去；
    enabled 强制置 True，保证返回的配置可直接用。
    """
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
    fb = llm.get("fallback") or {}
    main_ok = bool(llm.get("enabled") and llm.get("api_key") and llm.get("base_url"))
    fb_ok = bool(fb.get("enabled") and fb.get("api_key") and fb.get("base_url"))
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
    """判断是否有至少一个可用模型（主或备都不为空）。"""
    return bool(llm_candidates(cfg))


def _label(name):
    """把模型角色名映射成日志里的人类可读标签。"""
    return "主模型" if name == "main" else "备用模型"


def _mark_ok(name, model):
    """记一次模型调用成功：清零失败计数、切换当前活跃模型。"""
    if name == "main":
        LLM_STATE["main_fail"] = 0
    if LLM_STATE.get("last_used") != name:
        LLM_STATE["last_used"] = name
        LOG.info("[llm] 当前使用%s：%s", _label(name), model)


def _mark_fail(name, exc):
    """记一次模型调用失败：主模型失败计数+1，达到阈值后触发熔断。"""
    LOG.warning("[llm] %s失败：%s", _label(name), exc)
    if name != "main":
        return
    LLM_STATE["main_fail"] = LLM_STATE.get("main_fail", 0) + 1
    if LLM_STATE["main_fail"] >= LLM_FAIL_THRESHOLD:
        LLM_STATE["cooldown_until"] = time.time() + LLM_COOLDOWN
        LOG.warning("[llm] 主模型连续失败 %d 次，熔断 %d 秒，期间优先使用备用模型",
                    LLM_STATE["main_fail"], LLM_COOLDOWN)


def _post_chat(llm, messages, stream=False, max_tokens=None, temperature=None, timeout=None):
    """发一次 HTTP POST 到 OpenAI 兼容接口 /chat/completions，返回响应对象。

    构造 Authorization Bearer token，按 stream 参数决定 Accept 头。
    """
    url = llm["base_url"].rstrip("/") + "/chat/completions"
    body = {
        "model": llm["model"],
        "messages": messages,
        "temperature": llm.get("temperature", 0.5) if temperature is None else temperature,
        "max_tokens": max_tokens or llm.get("max_tokens", 2000),
        "stream": stream,
    }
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
    return urllib.request.urlopen(req, timeout=timeout or llm.get("timeout", 180))


def _stream_once(llm, messages, first_token_timeout):
    """真正读一次 SSE 流；首字超时抛 TimeoutError。

    计时必须从请求发出前开始：模型可能把几十秒全耗在建连和排队上，
    响应头回来后才开始吐字，若从 resp 拿到后才计时，超时永远不会触发。
    空 choices（某些网关在流末尾补的用量块）直接跳过，避免 IndexError 打断整条流。
    """
    started = time.time()
    resp = _post_chat(llm, messages, stream=True)
    try:
        got = False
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
            except Exception:
                continue
            if piece:
                got = True
                yield piece
    finally:
        resp.close()


def llm_stream_iter(cfg, messages, first_token_timeout=90):
    """主 → 备依次尝试流式生成；同一候选失败先原样重试一次再换下一个。

    只有「还没吐出任何字」时失败才允许重试/切换，避免半截拼接。
    一次失败就切备用会让 glm 悄悄接管大量回答，先重试再说。
    """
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
                _mark_fail(name, exc)
                LOG.warning("[G-08] %s 第 %d 次调用失败：%s", llm.get("model"), attempt,
                            str(exc)[:120])
    raise last or RuntimeError("所有模型均不可用")


def _complete_with(llm, messages, max_tokens=1200, temperature=0.3, timeout=None):
    """非流式调一次模型，返回纯文本内容；空 choices 视为空回复交由上层兜底。"""
    resp = _post_chat(llm, messages, stream=False, max_tokens=max_tokens,
                      temperature=temperature, timeout=timeout or llm.get("timeout"))
    try:
        obj = json.loads(resp.read().decode("utf-8", "ignore"))
        # 同上：空 choices 视为空回复，交由上层兜底，不要抛异常
        choices = obj.get("choices") or []
        if not choices:
            return ""
        return (choices[0].get("message") or {}).get("content") or ""
    finally:
        resp.close()


def llm_complete(cfg, messages, max_tokens=1200, temperature=0.3, timeout=None):
    """非流式完整对话：主→备依次尝试，全部失败则抛出最后一次异常。"""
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


def route_agent(question, cfg):
    """专家路由：先按关键词最长匹配；未命中且模型可用则调小模型二次分类；
    都失败则回落到 general 启程规划助手。返回 (专家配置, 方式, 说明)。"""
    agents = cfg["routing"]["agents"]
    best_agent, best_kw, best_len = None, None, 0
    for a in agents:
        for kw in a.get("keywords", []):
            if kw and kw in question and len(kw) > best_len:
                best_agent, best_kw, best_len = a, kw, len(kw)
    if best_agent:
        return best_agent, "rule", "词根命中「%s」" % best_kw

    if llm_ready(cfg):
        try:
            catalog = "\n".join(
                "- %s：%s" % (a["id"], a["persona"]) for a in agents if a["id"] != "general"
            )
            msgs = [
                {
                    "role": "system",
                    "content": "你是意图分类器。只输出 JSON，不要解释。可选值见列表，无法归类输出 general。",
                },
                {
                    "role": "user",
                    "content": "可选领域：\n%s\n\n用户问题：%s\n\n输出格式：{\"agent\":\"learning\"}" % (catalog, question),
                },
            ]
            # 调度也走 deepseek（glm-4-flash 只留给 RAG）。只在词根未命中时才走到这里，
            # 慢一点没关系；原来给 glm 的 4s 超时对 deepseek 必挂，给足 25s 并重试一次。
            m2 = _intent_model(cfg)
            out = None
            if m2:
                for attempt in range(1 + m2.get("retries", 1)):
                    try:
                        out = _complete_with(m2, msgs, max_tokens=40, temperature=0, timeout=25)
                        if (out or "").strip():
                            break
                    except Exception as exc:
                        out = None
                        LOG.warning("[R-01] 路由第 %d 次模型调用失败：%s", attempt + 1, str(exc)[:100])
            else:
                out = llm_complete(cfg, msgs, max_tokens=40, temperature=0, timeout=25)
            m = re.search(r'"agent"\s*:\s*"([a-z_]+)"', out or "")
            if m:
                for a in agents:
                    if a["id"] == m.group(1):
                        return a, "model", "词根未命中，模型判定为「%s」" % a["name"]
        except Exception as exc:
            if type(exc).__name__ in ("timeout", "TimeoutError", "URLError"):
                detail = "模型判定超时，落通用兜底（问题越具体越快）"
            else:
                detail = "模型判定失败（%s），落通用兜底" % type(exc).__name__
        else:
            detail = "词根未命中，模型未给出有效分类，落通用兜底"
    else:
        detail = "词根未命中，未接入模型，落通用兜底"
    general = [a for a in agents if a["id"] == "general"][0]
    return general, "fallback", detail


# ---------------------------------------------------------------- 问题类型
CN_NUM = ["一", "二", "三", "四", "五", "六"]


def pick_variant(t, cue):
    """命中词落在 rec_cues 里就换变体骨架（如 L4 的资源推荐型），否则用主骨架。"""
    v = (t.get("variants") or {}).get("rec")
    if v and cue in (t.get("rec_cues") or []):
        merged = dict(t)
        for k in ("name", "lead", "sections", "rules", "min_chars", "max_chars", "action"):
            if k in v:
                merged[k] = v[k]
        merged["_variant"] = "rec"
        return merged
    return t


# ---------------------------------------------------------------- 类型判定
# 判定分四层，从准到糙：
#   L0 切分   —— 一句话里多个诉求，按问号/逗号切开，取主问（纯规则，零成本）
#   L1 模型   —— 小模型判主类型 + 次类型 + 置信度（与检索并行，首字延迟不增加）
#   L2 词根   —— 模型不可用/超时/低置信时，用配置里的词根表兜底
#   L3 默认   —— 归方案类
# 词根不再单独决定结论：它只在模型拿不到结果时生效，并作为模型判定的对照记进日志。

INTENT_CACHE = {}
INTENT_CACHE_MAX = 500
INTENT_LOCK = threading.Lock()

# 特指疑问词：出现即说明在问"什么/哪/怎么/多少"，不是在求证一句话对不对
WH_WORDS = ("什么", "啥", "哪", "怎么", "如何", "多少", "几", "谁", "为什么", "为啥", "多久")

# 追问提示词里随档案开关切换的两段：有档案时核对冲突，没档案时禁止假定任何事实。
_ASK_INPUTS = ("家长原话、【档案摘要】" if USE_PROFILE
               else "家长原话、【本次会话已答的信息】（没有孩子档案）")
_PRINCIPLE_2 = (
    (
        "原则二【冲突最优先】先逐项核对【档案摘要】与家长原话：年级、区县、预算、目标国家。"
        "原话提到的值与档案不一致（含家长用「什么区」「别的学校」这类模糊说法指代另一个值）时，"
        "第一条追问必须是「按哪个算」，选项给「按我刚说的 / 按档案 / 两种都按」，并给该条加 \"conflict\":1。不许静默替家长决定。\n"
    ) if USE_PROFILE else (
        "原则二【没有档案，一句都不许假定】你看不到任何孩子档案。年级、区县、预算、目标国家这些，"
        "家长原话没说、本次会话也没答过的，只能作为追问去问，绝不能当成已知前提写进任何判断。"
        "同一会话里已经答过的不再问第二遍。\n"
    )
)
_PRINCIPLE_3_SRC = "档案或公开资料" if USE_PROFILE else "公开资料"

INTENT_SYS = (
    "你是家长提问分类器。判断家长这句话要什么，只输出 JSON，不要解释。\n"
    "\n"
    "五类：\n"
    "L1 检核/求证：家长先摆出一个说法或判断，再问它对不对、靠不靠谱、来不来得及。\n"
    "L2 决策/对比：在两个以上选项里要拍板。\n"
    "L3 原因/依据：问为什么、凭什么、原理是什么。\n"
    "L4 概念/信息：问定义、参数、价格、年龄门槛、政策原文内容。\n"
    "L5 方案/行动：问路径、办法、怎么走、下一步做什么、有没有好的做法。\n"
    "\n"
    "判定要点：\n"
    "1. 句中出现「A 还是 B」「X 和 Y 怎么选」「选哪个」「哪个好」这类二选一，primary 一律 L2，"
    "句尾带「呢」「吗」也不改判，句中出现「报名线上还是线下」同样归 L2。\n"
    "2. 句尾的「吗」不构成求证。「有好的建议吗」「有什么途径吗」「学费贵吗」是在要方案或信息，不是 L1。\n"
    "   只有句子里已经含有一个待检验的判断（是不是/该不该/真的/靠谱）才是 L1。\n"
    "3. 一句话含多个诉求时先切分，primary 取家长最想要的那个：带「怎么/如何/建议/规划」的诉求优先。\n"
    "4. 费用、名额、年份、政策条文这类客观查询归 L4；要一条可执行的路线归 L5。\n"
    "5. 拿不准时宁可给 L5 或 L4，不要给 L1。\n"
    "\n"
    "追问完全由你决定。你手里有两样输入：" + _ASK_INPUTS + "。八条原则，按顺序执行：\n"
    "原则一【一轮问完】要家长拍板的事这一轮全部问完，答完直接出方案，中途不再打断。问得少比问得多好。\n"
    + _PRINCIPLE_2 +
    "原则三【只问决策，不问事实】能从" + _PRINCIPLE_3_SRC + "查到的（学费、名额、政策条文、年份、划片范围）一律不问。"
    "追问只问只有家长自己知道的取舍：偏好、预算上限、时间投入、否决条件。\n"
    "原则四【每条必须改变答案】想象两个不同答案会导出两份不同方案，才值得问；答了方案也不变的，删掉。\n"
    "原则五【挂在原话上】每条给 anchor：家长原话里连续出现的 2—8 个字。找不到 anchor 的追问对哪道题都成立，是模板，删掉。\n"
    "原则六【依赖排序】一条追问的选项取决于另一条还没答的问题时（先问方向才有该方向的预算），只保留前一条，后一条等下一轮。\n"
    "原则七【让家长点一下就能过】每条 2—4 个互斥选项，按最可能的情况指定 rec；label 一句问话不超过 30 字；"
    "why 不超过 20 字，说清这条怎么改变答案。\n"
    "原则八【专家视角】参考【专家关注项】，从「这个方案要成立还缺什么」出发想追问，"
    "不是从「表单还空着什么字段」出发。是否值得问你自己判断，不必凑满条数。\n"
    "原则九【不许复述】追问不是把家长的问题换个说法问回去：「线上和线下哪种更适合」"
    "「途径有哪些」「学费是多少」都只是原句换皮或反问事实，一律删掉。"
    "二选一的题，追问要落在两个选项的差别上：问家长最在乎什么、哪个条件一票否决。"
    "追问的选项必须是影响取舍的具体条件（如「<差异维度一>」「<差异维度二>」），"
    "不许把原题的两个选项本身当选项填回去——「线上/线下」就是替家长把题再答一遍。\n"
    "条数上限：primary 是 L1 或 L4 最多 2 条，L2/L3/L5 最多 3 条。纯查定义（「X 是什么意思」）可给空数组。\n"
    "\n"
    "下面示例里的文字只是格式示意，一个字都不许抄进你的输出：\n"
    '{"split":["<诉求一>","<诉求二>"],"primary":"L4","secondary":[],"confidence":0.0,'
    '"ask":[{"key":"<前提名 2-6 字>","anchor":"<家长原话里的片段>",'
    '"label":"<一句问话，30 字内>","why":"<怎么改变答案，20 字内>",'
    '"options":["<选项一>","<选项二>"],"rec":"<最可能的那个选项>","conflict":0}]}'
)


def is_ab_choice(question):
    """判断是否是「A 还是 B」「X 和 Y 怎么选」结构。纯规则判定，零成本。"""
    q = question or ""
    if re.search(r"(最好还是|不如还是|建议还是|可能还是)", q):
        return False
    if re.search(r"(还是|抑或)", q):
        return True
    if re.search(r"(选哪个|哪个好|选哪|怎么选|哪个更|该选哪)", q):
        return True
    return False


def split_questions(question):
    """把一句话按问号/逗号切成若干诉求，返回主诉优先的切分结果。"""
    parts = [p.strip() for p in re.split(r"[？?！!；;\n]+", question) if p.strip()]
    out = []
    for p in parts:
        # 逗号只在两侧都像独立诉求时才切（右侧带疑问词）
        segs = re.split(r"[，,]", p)
        buf = ""
        for s in segs:
            s = s.strip()
            if not s:
                continue
            if buf and any(w in s for w in WH_WORDS + ("吗", "么")):
                out.append(buf)
                buf = s
            else:
                buf = (buf + "，" + s) if buf else s
        if buf:
            out.append(buf)
    return out or [question]


def _intent_model(cfg):
    """分类/追问/路由调度共用模型：deepseek（glm-4-flash 只留给 RAG）。

    慢可以接受，失败靠 retries 重试。显式写全 base_url/api_key，
    不继承 llm.fallback——否则换主/备模型会连带把调度打歪。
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
        "max_tokens": ic.get("max_tokens", 480),
        "retries": int(ic.get("retries", 1)),
    }


def profile_line(child, question=""):
    """给分类模型看的档案摘要：原则二（冲突核对）的输入，一行塞下全部关键字段。

    目标国家 / 预算只在问题确实涉及出境、费用时才给。无条件塞进去的后果是
    灾难性的：档案里留着测试用的「新加坡 / 中国香港」，家长问「高一插班风险」，
    模型就会把它重写成「去新加坡/香港读高中还是读国际部」，整篇答非所问。
    档案里的旧意向，绝不能变成这道题的前提。
    """
    if not child:
        return "（未建档案）"
    q = question or ""
    parts = []
    if child.get("grade"):
        parts.append("年级=%s" % child["grade"])
    loc = loc_of(child)
    if loc:
        parts.append("区县=%s" % loc)
    it = child.get("intention") or {}
    inv = (it.get("invest") or "").strip()
    if inv and (not q or any(w in q for w in BUDGET_WORDS)):
        parts.append("预算=%s" % inv)
    ctry = (it.get("country") or "").strip()
    if ctry and (not q or any(w in q for w in COUNTRY_WORDS)):
        parts.append("目标国家=%s" % ctry)
    return "；".join(parts) or "（关键字段均未填）"


def expert_line(agent):
    """专家必填槽位列表，喂给意图模型参考（模型决定是否追问，不下发表单）。"""
    slots = (agent or {}).get("slots") or []
    lines = []
    for s in slots:
        if not s.get("key"):
            continue
        line = "%s（%s%s）" % (s["key"], s.get("label") or "",
                              "，必填" if s.get("required") else "")
        opts = s.get("options") or []
        if opts:
            line += " 可选：" + "/".join(str(o) for o in opts[:5])
        lines.append(line)
    return "专家关注项：%s" % "；".join(lines) if lines else ""


def intent_from_model(question, cfg, child=None, agent=None):
    """调模型做五类判定 + 追问建议；失败靠 retries 重试，仍失败返回 None。

    结果缓存进 INTENT_CACHE（见 detect_intent），同题二次命中零成本。
    """
    m = _intent_model(cfg)
    if not m:
        return None
    parts = split_questions(question)
    hint = ""
    if len(parts) > 1:
        hint = "\n（初步切分，仅供参考：%s）" % " ｜ ".join(
            "%d.%s" % (i + 1, p) for i, p in enumerate(parts))
    # 档案关闭时一整行都不给——空档案摘要也会被模型当成"这个孩子什么都没填"，
    # 反过来去追问年级区县，等于用不存在的前提污染这道题。
    user = "家长问题：%s%s" % (question, hint)
    if USE_PROFILE:
        user += "\n档案摘要：%s" % profile_line(child)
    ex = expert_line(agent)
    if ex:
        user += "\n" + ex
    msgs = [
        {"role": "system", "content": INTENT_SYS},
        {"role": "user", "content": user},
    ]
    out = None
    for attempt in range(1 + m.get("retries", 1)):
        try:
            out = _complete_with(m, msgs, max_tokens=m["max_tokens"], temperature=0,
                                 timeout=m["timeout"])
            if (out or "").strip():
                break
            LOG.warning("[T-01] 分类第 %d 次调用返回空回复（%s）", attempt + 1, m["model"])
        except Exception as exc:
            out = None
            LOG.warning("[T-01] 分类第 %d 次调用失败（%s）：%s", attempt + 1, m["model"],
                        str(exc)[:120])
    # 分类失败必须留痕：静默返回 None 会让词根兜底悄悄接管，
    # 「途径」把港大题判成 L5 这类事故查不到根源就是这么来的。
    if not (out or "").strip():
        LOG.warning("[T-01] 分类重试后仍失败（%s），本次退词根判定", m["model"])
        return None
    # 有的模型（glm 系）喜欢把 JSON 包进 ```json 围栏，先剥掉再解析
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (out or "").strip())
    obj = None
    hit = re.search(r"\{[\s\S]*\}", cleaned)
    if hit:
        try:
            obj = json.loads(hit.group(0))
        except Exception:
            obj = None
    if not isinstance(obj, dict):
        # 预览里带 "conf 就到头，多半是 max_tokens 把 JSON 截断了——
        # 180 这种小配额不够 split+secondary+confidence+ask 一起输出
        LOG.warning("[T-01] 分类模型输出无法解析为 JSON（疑似截断）：%r", (cleaned or "")[:100])
        return None
    primary = str(obj.get("primary") or "").strip().upper()
    if primary not in ("L1", "L2", "L3", "L4", "L5"):
        LOG.warning("[T-01] 分类模型给出的类型无效：%r", primary)
        return None
    sec = [str(x).strip().upper() for x in (obj.get("secondary") or []) if str(x).strip().upper() in
           ("L1", "L2", "L3", "L4", "L5")]
    # 置信度只作参考：小模型经常直接给 0 或 1，给 0 不代表它没把握，
    # 所以 0 一律当作"未给"（None），只有明确落在 (0,0.5) 才算低置信。
    try:
        conf = float(obj.get("confidence"))
    except Exception:
        conf = None
    if conf is not None and (conf <= 0 or conf > 1):
        conf = None
    split = [str(x).strip() for x in (obj.get("split") or []) if str(x).strip()]
    # 冲突豁免需要知道真冲突是什么：代码侧检出后传给机械闸
    conflicts = detect_updates(question, child) if child else []
    asks = _parse_ask(obj, question, conflicts)
    # 原始条数必须留痕：追问 0 条时才分得出「模型没给」还是「被机械闸拦了」
    raw_n = len(obj.get("ask") or [])
    if raw_n != len(asks):
        LOG.info("[T-01] 模型追问原始 %d 条，校验后保留 %d 条", raw_n, len(asks))
    return {"primary": primary, "secondary": _filter_secondary([x for x in sec if x != primary], question),
            "confidence": conf, "split": split, "ask": asks}


# 追问由模型一并给出（和类型判定同一次调用，不额外增加延迟）。
# 这里只做机械校验（格式/锚点/去重），不判断「该不该问」——那是提示词的事。
# 上限 3 条：类型配额（L1/L4=2，L2/L3/L5=3）由 plan_clarify 按 ask_max 再裁。
ASK_MAX = 3
FACT_WORDS = ("年级", "几年级", "区县", "哪个区", "成绩", "分数", "排名", "学校名",
              # 目标年份永远可由年级推算（timeline_facts），问家长等于没算
              "哪一年", "哪年")
# 太泛的锚点等于没有锚点：「孩子」「这件事」能在任何题里出现，
# 拿它们当 anchor 就是在给模板开绿灯。
WEAK_ANCHORS = {"孩子", "这个", "那个", "事情", "问题", "情况", "方面", "现在",
                "时候", "一下", "我们", "你们", "请问", "还是", "什么", "怎么"}
# 模型常把自己「需要的信息」当成「家长该选的前提」：
# 「香港大学的学费是多少」「申请流程是怎样的」——这些是家长来问我们的，
# 反过来问家长既荒谬又暴露系统不会答。这类追问一律丢。
ASK_FACT_WORDS = ("是多少", "多少钱", "流程是", "有哪些", "优缺点", "区别", "是什么",
                  "怎么样", "如何办理", "贵不贵", "哪个好", "是怎样的",
                  "是指", "什么意思", "指什么", "含义", "概念是", "定义")

# 求证词：家长已经摆出一个判断在等确认。这类问题归 L1，
# 但必须同时没有特指疑问词——「为什么」「怎么」说明他要的是原因或办法，不是点头。
CERTAIN_WORDS = ("真的", "是不是", "对不对", "对吗", "靠谱", "算不算", "值不值",
                 "有必要", "来得及", "行不行", "好不好", "能不能")
# 复述问题式的"追问"：看着像提问，其实只是把家长的话换了个说法，答了也不改变结论
# 「了解/哪种/更适合」开头的问句几乎都是原句换皮——「了解途径有哪些」
# 「线上和线下哪种更适合」就是家长刚问完的话，问回去等于没问。
ECHO_WORDS = ("您想了解", "您希望了解", "想了解哪", "想知道哪", "需要了解哪", "帮您分析",
              "了解", "哪种", "更适合", "更合适")
# 升学/路径类话题才存在"现在走还是先准备"这种前提，别的问题问它是模板残留
PLAN_WORDS = ("升学", "择校", "留学", "国际", "港", "高考", "中考", "转轨",
              "规划", "路线", "途径", "报班", "志愿", "报考", "身份")
PATH_TEMPLATE = ("现在就走", "先做准备", "这条路", "多久内落地", "时间窗口")


def _echo_question(label, question):
    """追问里出现问题原句的连续片段，就是复述，不是追问。"""
    q = re.sub(r"[，。？！、,?！\s]", "", question or "")
    t = re.sub(r"[，。？！、,?！\s]", "", label or "")
    for n in (14, 12, 10, 8):
        for i in range(0, max(0, len(q) - n) + 1):
            if q[i:i + n] in t:
                return True
    return False


def _similar_label(a, b):
    """两条追问问的是不是同一件事：共享 4 个以上汉字就算重复。

    「孩子具体是什么表现」和「孩子最让您头疼的具体表现」共享 7 个字，
    家长看到的就是同一个问题问了两次。
    """
    x = set(re.sub(r"[^\u4e00-\u9fa5a-zA-Z0-9]", "", a or ""))
    y = set(re.sub(r"[^\u4e00-\u9fa5a-zA-Z0-9]", "", b or ""))
    return len(x & y) >= 4


def _parse_ask(obj, question, conflicts=()):
    """校验模型给的追问：机械闸门（格式/锚点/去重/非事实），宁缺毋滥。"""
    out = []
    for a in (obj.get("ask") or []):
        if len(out) >= ASK_MAX:
            break
        if not isinstance(a, dict):
            continue
        key = str(a.get("key") or "").strip()
        label = str(a.get("label") or "").strip()
        opts = [str(x).strip() for x in (a.get("options") or []) if str(x).strip()][:4]
        if not key or not label or len(opts) < 2:
            continue
        if len(key) > 12 or len(label) > 60:
            continue
        # 追问必须锚在本题的对象上：anchor 得是家长原话里真实存在的一段。
        # 模型最常犯的错是把示例里的「现在就走还是先做准备」抄过来，
        # 抄来的句子在本题里找不到锚点，在这里一刀切掉。
        # 这一关比关键词匹配可靠：它不判断「这句话像不像追问」，
        # 只判断「这句话是不是冲着本题说的」。
        anchor = str(a.get("anchor") or "").strip()
        if not (2 <= len(anchor) <= 8) or anchor not in question or anchor in WEAK_ANCHORS:
            why_bad = ("不在原句里" if anchor not in question
                       else "太泛" if anchor in WEAK_ANCHORS else "长度不合法")
            LOG.info("[P-06] 丢弃模板追问（锚点%s）| %s | anchor=%r", why_bad, label, anchor)
            continue
        conflict = a.get("conflict") in (1, "1", True, "true")
        if conflict and conflicts:
            # 必须对着冲突值问（原话里的新值出现在追问文本里）
            surface = label + "".join(opts) + anchor
            if not any(u["value"] in surface for u in conflicts):
                conflict = False
        elif conflict:
            conflict = False
        if not conflict:
            # 问事实是无效追问：系统已有档案，或者根本推得出来
            if any(w in key or w in label for w in FACT_WORDS):
                continue
            # 反过来问家长「学费是多少」——这是家长问我们的，不是他该答的前提
            if any(w in label for w in ASK_FACT_WORDS):
                LOG.info("[P-06] 丢弃反问事实的追问 | %s", label)
                continue
        # 复述问题不算追问
        if any(w in label for w in ECHO_WORDS) or _echo_question(label, question):
            continue
        # 把升学路径的前提套到作业拖拉上，是模型抄示例，不是真缺口
        if not any(w in question for w in PLAN_WORDS) and any(w in label for w in PATH_TEMPLATE):
            continue
        # 和已选中的追问重复
        if any(_similar_label(label, x["label"]) for x in out):
            continue
        rec = str(a.get("rec") or "").strip()
        out.append({
            "key": key,
            "label": label,
            "anchor": anchor,
            "why": str(a.get("why") or "").strip()[:60],
            "options": opts,
            "rec": rec if rec in opts else opts[0],
            "conflict": 1 if conflict else 0,
        })
    return out


# 次类型必须有句子里的字面依据，否则模型会把"顺手提一句"当成第二个诉求。
SEC_CUES = {
    "L1": ("是不是", "对不对", "对吗", "靠谱", "真的", "算不算", "来得及", "有必要"),
    "L2": ("还是", "选哪", "哪个", "对比", "二选一", "要不要"),
    "L3": ("为什么", "为啥", "原因", "原理", "凭什么"),
    "L4": ("多少", "贵", "费用", "学费", "收费", "几岁", "多大", "是什么", "什么意思",
           "什么叫", "区别", "名额", "分数", "条件"),
    "L5": ("怎么", "如何", "建议", "办法", "规划", "步骤", "路径", "途径", "路线"),
}


def _filter_secondary(sec, question):
    """保留在句子里能找到字面依据的次类型，最多 1 个。"""
    out = [x for x in sec if any(c in question for c in SEC_CUES.get(x, ()))]
    return out[:1]


def intent_from_rules(question, cfg):
    """词根兜底：按配置 cues 顺序匹配，命中即停；未命中回 default 类型。"""
    ic = cfg.get("intent") or {}
    types = {t["id"]: t for t in (ic.get("types") or [])}
    default_id = ic.get("default") or "L5"
    for tid in (ic.get("order") or []):
        if tid == default_id:
            continue
        t = types.get(tid)
        if not t:
            continue
        hit = next((c for c in (t.get("cues") or []) if c in question), None)
        if hit:
            return pick_variant(t, hit), "词根命中「%s」" % hit
    # 方案类词根要先于「句尾吗」规则：「有好的建议吗」含"建议"，不是在求证。
    # 这类词不参与上面的循环（方案类是默认类型），单独查一次。
    d0 = types.get(default_id)
    if d0:
        hit5 = next((c for c in (d0.get("cues") or []) if c in question), None)
        if hit5:
            return pick_variant(d0, hit5), "词根命中「%s」" % hit5
    if re.search(r"[吗么]\s*[？?!！]?\s*$", question) and not any(w in question for w in WH_WORDS):
        l1 = types.get("L1")
        if l1:
            return l1, "句尾是非问且无特指疑问词 → 归入检核/求证"
    return types.get(default_id), "词根未命中 → 归入方案类"


def _remember_intent(key, tid, why, cue, sec, ask=None):
    """缓存一次完整的判定结果（含追问），按问题原文为 key。"""
    with INTENT_LOCK:
        if len(INTENT_CACHE) >= INTENT_CACHE_MAX:
            INTENT_CACHE.clear()
        INTENT_CACHE[key] = (tid, why, cue, list(sec or []), list(ask or []))


def cached_ask(question):
    """取同一道题上次模型给的追问建议（判定阶段一起算出来的，不额外调用）。"""
    with INTENT_LOCK:
        cached = INTENT_CACHE.get((question or "").strip())
    return list(cached[4]) if cached else []


def detect_intent(question, cfg, child=None, agent=None):
    """类型判定主入口：模型优先，词根保底，结果按问题缓存。

    缓存命中直接返回（含追问），不重复调模型；shadow 模式只记日志不改结论。
    """
    ic = cfg.get("intent") or {}
    if not ic.get("enabled"):
        return None, "未启用"
    types = {t["id"]: t for t in (ic.get("types") or [])}
    default_id = ic.get("default") or "L5"
    mode = ((ic.get("llm") or {}).get("mode") or "on").lower()

    key = question.strip()
    with INTENT_LOCK:
        cached = INTENT_CACHE.get(key)
    if cached:
        tid, why, cue, sec, _ask = cached
        t = types.get(tid)
        if t and sec:
            t = dict(t)
            t["_secondary"] = list(sec)
        return (pick_variant(t, cue) if (t and cue) else t), why + "（缓存）"

    # 词根先算一次：既是兜底，也是模型判定的对照
    rule_t, rule_why = intent_from_rules(question, cfg)
    rule_id = rule_t["id"] if rule_t else default_id

    got = None
    try:
        got = intent_from_model(question, cfg, child, agent)
    except Exception as exc:
        LOG.warning("[T-01] 模型判定失败：%s：%s", type(exc).__name__, str(exc)[:120])

    if got:
        tid = got["primary"]
        conf = got["confidence"]
        conf_txt = "置信 %.2f" % conf if conf is not None else "未给置信"
        if mode == "shadow":
            # 影子模式：只记日志，仍按词根结论作答，用于上线前比对
            LOG.info("[T-01] 模型判定 shadow | 模型=%s | 词根=%s | %s | 次类=%s | 切分=%s",
                     tid, rule_id, conf_txt, ",".join(got["secondary"]) or "-",
                     " / ".join(got["split"]) or "-")
            t = types.get(rule_id) or rule_t
            _remember_intent(key, rule_id, rule_why, None, [], got.get("ask"))
            return t, rule_why
        # 二选一结构是确定性的：模型常把它当方案题，
        # 「四线城市报名围棋是线上还是线下」就被判成 L5，
        # 于是追问弹出「什么时候落地」。这里直接改判，不给模型留空间。
        if is_ab_choice(question):
            if tid != "L2":
                LOG.info("[T-01] 二选一结构 → 改判 L2（模型给 %s）", tid)
                tid = "L2"
        elif any(w in question for w in CERTAIN_WORDS) and not any(w in question for w in WH_WORDS):
            # 家长已经摆出一个判断在等确认（「学奥数真的有用吗」），模型容易读成
            # 「问原因」给 L3。判据是求证词，不是「吗」——「有好的建议吗」不受影响。
            if tid != "L1":
                LOG.info("[T-01] 求证词 → 改判 L1（模型给 %s）", tid)
                tid = "L1"
        t = types.get(tid)
        if t:
            if got["secondary"]:
                t = dict(t)
                t["_secondary"] = got["secondary"]
            agree = "一致" if tid == rule_id else "覆盖词根 %s" % rule_id
            why = "模型判定 %s（%s，%s%s）" % (
                tid, conf_txt, agree,
                "；次类 " + ",".join(got["secondary"]) if got["secondary"] else "")
            if conf is not None and conf < 0.5:
                why += "；置信偏低，已并入词根结论"
                t = types.get(rule_id) or t
                tid = rule_id
            cue = next((c for c in (t.get("cues") or []) if c in question), None)
            _remember_intent(key, tid, why, cue, got["secondary"] if tid == got["primary"] else [],
                             got["ask"])
            LOG.info("[T-01] 模型判定 | %s | %s | 词根=%s | 次类=%s | 切分=%s",
                     tid, conf_txt, rule_id,
                     ",".join(got["secondary"]) or "-", " / ".join(got["split"]) or "-")
            return pick_variant(t, cue) if cue else t, why

    # 失败不写缓存：缓存只放模型真实判定的结果。否则一次网络抖动会把
    # 词根结论固化成 500 条缓存——「途径」判 L5 就是这么烙进去的，
    # 重启服务都洗不掉。宁可下次同题多花一次分类调用，也不固化错误。
    return rule_t, ("模型不可用，" if not got else "模型结论无效，") + rule_why


def intent_block(intent):
    """把类型骨架拼成提示词片段：角色表达 + 特别规范 + 章节列表 + 字数配额。"""
    if not intent:
        return ""
    secs = intent.get("sections") or []
    lo_all, hi_all = intent.get("min_chars", 300), intent.get("max_chars", 520)
    # 首段 60 + 固定两章 70 + 标题与换行约 20，剩下的才是正文
    per = max(60, (hi_all - 150) // max(1, len(secs)))
    if intent.get("action"):
        per = max(50, (hi_all - 180) // max(1, len(secs)))
    per = min(per, 90)
    lines = ["## %s、%s" % (CN_NUM[i] if i < len(CN_NUM) else str(i + 1), nm)
             for i, nm in enumerate(secs)]
    if intent.get("action"):
        lines.append("## 先做一件事")
    lines.append("## 给您的提醒")
    lines.append("## 下一步可以问")
    # 配额单独成段、按节编号，绝不能写进标题行：写进去模型会把括号原样抄成标题
    quota_lines = "；".join("%s 不少于 50 字、不超过 %d 字" % ((CN_NUM[i] if i < len(CN_NUM) else str(i + 1)), per)
                            for i in range(len(secs)))
    if intent.get("action"):
        quota_lines += "；先做一件事 ≤25 字"
    quota_lines += "；给您的提醒、下一步可以问各 ≤35 字"
    # 模型爱在结尾补一段「（注：参考[1]显示……）」，把 35 字的反问章写成 120 字。
    # 只靠配额压不住，必须明确「到这就结束」。
    quota_lines += ("。全文写到「下一步可以问」就结束，后面不许再有任何括注、注释、"
                    "参考文献汇总、总结语或补充说明；该章最多 2 个问句，每个问句不超过 20 字")
    rule_txt = ""
    rules = intent.get("rules") or []
    if rules:
        rule_txt = "本题类型特别规范（与统一要求同等效力）：\n" + "".join("- %s\n" % r for r in rules)
    # 角色与表达来自竞品提示词：规则只能约束「不许写什么」，
    # 定不了「以什么身份、什么口气写」。这一段负责定调，改成规则会失效。
    role_txt = ""
    if intent.get("role"):
        role_txt = "【本题角色】%s\n" % intent["role"]
    if intent.get("voice"):
        role_txt += "【本题表达】比统一要求的措辞规范更具体，冲突时以本节为准：\n" \
                    + "".join("- %s\n" % v for v in intent["voice"])
    sec_rule = ""
    sec = intent.get("_secondary") or []
    if sec:
        # 一句话叠了两类诉求时，主骨架照旧，次诉求补一小节：
        # 主类型是方案，不等于可以不回答同一句里问的价格。
        sec_rule = ("本问题另含 %s 类诉求：骨架不变，在正文对应章节内补一小节正面回答它，"
                    "不要另起一级标题，也不要只答主诉求。\n" % "、".join(sec))
    return (
        "\n【本题类型】%s（%s）\n"
        "%s"
        "%s（首段不超过 60 字，一句话说完，不讲背景）\n"
        "%s\n"
        "%s"
        "骨架固定：按下面顺序写，标题文字可按内容微调，但不得增删章节、不得改顺序。\n"
        "%s\n"
        "字数配额（硬要求）：%s。每节最多 3 条要点、每条不超过 25 字；"
        "标题行和正文都只写内容本身，不得出现任何字数说明、字数统计、表情符号或括号注解；"
        "某节写超了就删解释句，只留结论和动作。\n"
        "「下一步可以问」只写 1—2 个有判断价值的反问，禁止写「还有什么想问的吗」，"
        "也不许重复【本次已知信息】里家长已经确认过的内容。\n"
        "全文硬上限 %d 字，目标 %d—%d 字。宁可少讲一个细节，也不许超。\n"
        % (intent.get("name"), intent.get("id"), role_txt,
           intent.get("lead", ""),
           rule_txt, sec_rule, "\n".join(lines), quota_lines,
           hi_all, lo_all, hi_all)
    )


def intent_postcheck(rid, intent, text):
    """G-12 后验：章节完整性 + 字数达标。纯日志记录，不阻断流式、不提示用户。"""
    if not intent:
        return
    secs = intent.get("sections") or []
    # 期望章节 = 正文章节 +（先做一件事）+ 给您的提醒 + 下一步可以问
    expect = len(secs) + (1 if intent.get("action") else 0) + 2
    heads = len(re.findall(r"(?m)^## ", text))
    n = len(text.strip())
    lo, hi = intent.get("min_chars", 300), intent.get("max_chars", 520)
    # 每节字数：按二级标题切段，取最长的一节
    longest, best = "-", -1
    for p in re.split(r"(?m)^## ", text)[1:]:
        title, _, body = p.partition("\n")
        if len(body) > best:
            best = len(body)
            longest = "[%s]%d字" % (title.strip()[:8], len(body))
    if heads != expect:
        verdict = "章节不符"
    elif n > hi:
        verdict = "超 %d 字" % (n - hi)
    elif n < lo:
        verdict = "少 %d 字" % (lo - n)
    else:
        verdict = "达标"
    msg = ("[%s] G-12 后验 | 章节 %d/%d | 字数 %d（要求 %d—%d）| 最长节 %s | %s"
           % (rid, heads, expect, n, lo, hi, longest, verdict))
    # 不达标进 WARNING：字数失控和模型漏章节是两类不同的问题，翻 info 日志看不出来
    (LOG.info if verdict == "达标" else LOG.warning)(msg)


# ---------------------------------------------------------------- 槽位判定
SYMPTOM_WORDS = ["粗心", "走神", "坐不住", "拖拉", "磨蹭", "慢", "做错", "不愿", "不想", "注意力", "记不住", "读不懂", "偏科", "厌学", "哭"]
DETAIL_WORDS = ["数学", "语文", "英语", "物理", "化学", "上课", "考试", "测验", "背诵", "阅读", "写字", "老师", "同学", "每天", "每周", "每次", "分钟", "小时", "一年级", "二年级", "三年级", "四年级", "五年级", "六年级", "初一", "初二", "初三", "高一", "高二", "高三", "成绩", "分数", "错题"]
DURATION_WORDS = ["两周", "一个月", "半年", "一年", "很久", "一直", "从小学", "开学", "最近", "上次"]
CITY_WORDS = ["北京", "上海", "天津", "重庆", "广州", "深圳", "杭州", "南京", "苏州", "成都", "武汉", "西安", "济南", "青岛", "郑州", "长沙", "合肥", "福州", "厦门", "宁波", "无锡", "石家庄", "太原", "沈阳", "大连", "长春", "哈尔滨", "南昌", "昆明", "贵阳", "南宁", "海口", "兰州", "银川", "西宁", "乌鲁木齐", "呼和浩特"]
# 以「区/县」结尾但不是行政区划的普通词：防止「学区房」「跨区转学」这类词被误抓成区县
DISTRICT_STOP = {"学区", "社区", "园区", "城区", "小区", "考区", "赛区", "辖区", "厂区", "景区",
                 "山区", "灾区", "营区", "防区", "跨区", "市区", "郊区", "本区", "外区", "分区"}


def find_district(text):
    """从文本中找区县名（带区/县后缀），过滤「学区」「社区」等普通词。"""
    for m in re.finditer(r"([\u4e00-\u9fa5]{1,8}?)(区|县)", text):
        tail = m.group(1)[-1] + m.group(2)  # 区名最后一字 + 后缀，如「学」+「区」=「学区」
        if tail in DISTRICT_STOP:
            continue
        stripped = clean_district(m.group(0))  # 去掉「北京市」这类城市前缀
        if stripped != m.group(0):
            return stripped
        return m.group(1)[-2:] + m.group(2)  # 无城市前缀：取末两字作区名（两字区名占绝大多数）
    return None


def guess_grade(text):
    """从文本中猜测年级（小学X年级 / 初X / 高X），认不出返回 None。"""
    m = re.search(r"(小学)?([一二三四五六1-6])年级", text)
    if m:
        n = m.group(2)
        return "小学" + n + "年级" if n in "123456" else n + "年级"
    m = re.search(r"(初|高)([一二三1-3])", text)
    if m:
        return m.group(1) + "中" + m.group(2) + "年级"
    return None


def slot_from_question(slot, question, child):
    """从当前这句话里抽取槽位值，返回 (值, 来源)。来源：input / profile。"""
    key = slot["key"]
    opts = slot.get("options") or []

    def pick_from_options():
        hits = [o for o in opts if o and o.replace(" ", "") in question.replace(" ", "")]
        return hits[0] if hits else None

    if key == "behavior":
        # 既要有症状描述，也要有具体信息（学科/场景/频次/时长），否则视为笼统 → 追问
        if len(question) >= 12 and any(w in question for w in SYMPTOM_WORDS) and any(w in question for w in DETAIL_WORDS):
            return question.strip(), "input"
        return None, None
    if key == "duration":
        hit = [w for w in DURATION_WORDS if w in question]
        return (hit[0], "input") if hit else (None, None)
    if key == "target_year":
        m = re.search(r"(20\d{2})\s*年", question)
        return ("%s 年" % m.group(1), "input") if m else (None, None)
    if key == "grade":
        # 通用槽位：孩子年级/学段。问题里提到以本次为准，否则看档案
        g = guess_grade(question)
        if g:
            return g.replace("小学", "").replace("初中", "初").replace("高中", "高"), "input"
        if child.get("grade"):
            return child["grade"], "profile"
        return None, None
    if key == "district":
        d = find_district(question)
        if d:
            return d, "input"
        city_hit = next((c for c in CITY_WORDS if c in question), None)
        if city_hit:
            # 只说了城市：档案同城有区县就静默补全，否则追问到区县级
            if child.get("district") and city_hit[:2] in ((child.get("city") or "") + (child.get("province") or "")):
                return city_hit + child["district"], "profile"
            return None, None
        if child.get("district") and child.get("city"):
            return loc_of(child), "profile"
        return None, None
    picked = pick_from_options()
    if picked:
        return picked, "input"
    intent = child.get("intention") or {}
    mapped = {
        "interest": intent.get("interest"),
        "direction": intent.get("direction"),
        "country": intent.get("country"),
        "budget": intent.get("invest"),
        "foundation": intent.get("foundation"),
    }.get(key)
    if mapped:
        return mapped, "profile"
    return None, None


# ---------------------------------------------------------------- 前提追问
# 追问只问「会改变结论的前提」，能推算的事实一律自己算，不问家长。
GRADE_SEQ = ["一年级", "二年级", "三年级", "四年级", "五年级", "六年级",
             "初一", "初二", "初三", "高一", "高二", "高三"]
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
           "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6}
# 提到这些词说明家长问的是大学/出境升学，时间尺度要按高考算
GAOKAO_WORDS = ("高考", "大学", "留学", "港", "志愿", "DSE", "JUPAS", "申请")
# 只有家长确实在问时间点，「按年级推目标年份」才有意义。
# 否则任何提到年级的题都会被推出一个年份，模型把它当成题目前提。
TIME_ASK_WORDS = ("哪一年", "什么时候", "何时", "几月", "几号", "截止", "报名", "入学",
                  "多久", "还有几年", "提前多久", "时间安排", "规划到几时")
# 只在确实问出境/身份时才把档案里的意向国家注入给模型。
# 否则「国际学校和公立学校怎么选」会拿到「新加坡 / 中国香港」，被答成
# 「新加坡与香港均非基础教育体系」这种胡话——无关事实比没有事实更危险。
COUNTRY_WORDS = ("港", "香港", "新加坡", "留学", "出国", "海外", "签证", "DSE",
                 "JUPAS", "受养人", "移民", "境外", "国际生")
# 只有问到钱，档案里的预算才进提示词。否则「三年级作文怎么写」也会拿到
# 「每年 5 万以内」，模型会莫名其妙地开始谈投入产出。
BUDGET_WORDS = ("学费", "费用", "多少钱", "贵", "预算", "花多少", "投入", "价格", "收费")


def grade_index_of(text):
    """年级文本 → 序号（一年级=0 … 高三=11），认不出返回 None。

    必须能认「高中一年级」这种写法：它同时含「高一」和「一年级」两个线索，
    旧实现按子串从后往前找，会先把「一年级」匹配上，把高一当成一年级，
    于是时间轴算成小学的时间轴。
    """
    g = (text or "").strip()
    if not g:
        return None
    m = re.search(r"高\s*中?\s*([一二三123])", g)
    if m:
        return 8 + _CN_NUM[m.group(1)]
    m = re.search(r"初\s*中?\s*([一二三123])", g)
    if m:
        return 5 + _CN_NUM[m.group(1)]
    m = re.search(r"([一二三四五六123456])\s*年级", g)
    if m:
        return _CN_NUM[m.group(1)] - 1
    return None


def grade_idx(child):
    """档案里的年级 → 序号（一年级=0 … 高三=11），认不出返回 None。"""
    return grade_index_of((child or {}).get("grade"))


def gaokao_year(child):
    """按年级推算高考年份：小学一年级 2026 入学 → 2038 高考。"""
    i = grade_idx(child)
    if i is None:
        return None
    return time.localtime().tm_year + (12 - i)


def years_to_gaokao(child):
    i = grade_idx(child)
    return None if i is None else 12 - i


_TAG_RE = re.compile(r"（[^）]*）")


def bare_value(v):
    """去掉「（本会话）」「（以档案为准）」这类后缀，取出真正的值。"""
    return _TAG_RE.sub("", (v or "")).strip()


def effective_grade(child, question, slots=None):
    """本轮生效的年级：问题里说的 > 本会话已确认的 > 档案。

    档案一个字不改（红线），但本轮所有推算（时间轴、目标年份）必须用它，
    否则会出现「提示词里写着高一，时间轴却是三年级的 2036 年高考」。
    """
    return guess_grade(question) or bare_value((slots or {}).get("grade")) or (child.get("grade") or "")


def derived_slot_value(slot, question, child):
    """target_year 是可推算字段：不弹窗问人，按学段节点直接算。

    问大学/出境 → 高考年；问小学段 → 小升初年；初中段 → 中考年。
    年级优先取问题里说的：家长说「现在高一」，目标年份就得按高一算。

    前提是家长真在问时间点。没问就不推——「高一插班有什么风险」被硬推出
    「2029 年入学」后，模型会把它当已确认前提，整篇按 2029 规划，跟插班无关。
    """
    if slot.get("key") != "target_year":
        return None
    if not any(w in question for w in TIME_ASK_WORDS):
        return None
    i = grade_index_of(effective_grade(child, question))
    if i is None:
        return None
    y = time.localtime().tm_year
    if any(w in question for w in GAOKAO_WORDS):
        return "%d 年" % (y + 12 - i)
    if i <= 5:
        return "%d 年" % (y + 6 - i)
    if i <= 8:
        return "%d 年" % (y + 9 - i)
    return "%d 年" % (y + 12 - i)


# 语义同组：问了「现在就走还是先了解」，就不必再问「多久内落地」——同一个缺口。
ASK_GROUPS = {"时间定位": "时间", "时间窗口": "时间", "落地时间": "时间",
              "目标截止": "时间", "当前起点": "起点", "当前阶段": "起点"}


def _dup_field(f, fields):
    g = ASK_GROUPS.get(f.get("key"))
    return bool(g) and any(ASK_GROUPS.get(x.get("key")) == g for x in fields)


# 档案写入规则：对话侧一律不写档案。
#
# 档案的唯一写入口是档案页（家长手动填写，POST /api/profile）。
# 对话里说的、选的、系统推的，全部只属于「本次会话上下文」，会话结束即失效。
#
# 为什么不允许「确认后写回」：家长一句「现在高二了」可能是举例、可能说别人家孩子、
# 也可能档案本身过期，系统无从分辨；一旦落档，距高考年数、时效判定、追问条件全部
# 跟着错，而且错得无法自我纠正——下次提问会拿错档案继续推。
# 竞品 e生涯 也不写档（单向覆盖，只影响当轮）；我们原实现既覆盖又写档，比它更糟。
DIALOG_NEVER_WRITES_PROFILE = True


def ask_conflict(question, child, answered=()):
    """档案与本次提问不一致 → 先问按哪个算，不许静默改档案。

    这是「档案被一句话改掉」的唯一正确处置：把冲突摊到家长面前，
    而不是替家长决定谁对。答案会决定本轮用哪个值，以及要不要写回档案。
    """
    out = []
    for u in detect_updates(question, child):
        if ("冲突：" + u["key"]) in answered:
            continue
        old = u["old"] or "未填"
        out.append({
            "key": "冲突：" + u["key"],
            "label": "档案里记的是「%s」，您刚提到「%s」，按哪个算？" % (old, u["value"]),
            "why": "这两个值对应的路线和时间窗口完全不同，按错了整篇都白写",
            "options": [
                "按我刚说的：%s" % u["value"],
                "按档案：%s（刚才是在举例或说别人家孩子）" % old,
                "先不改，两种都按",
            ],
            "rec": "按我刚说的：%s" % u["value"],
            "_field": u["key"],
            "_value": u["value"],
        })
    return out


def _apply_conflict(field, answer, question, child, slots, ctx, trace):
    """裁决「档案 vs 本次提问」。裁决结果只进本会话上下文，档案保持原样。"""
    old = child.get(field) or ""
    if field == "grade":
        new_val, label = guess_grade(question) or "", "就读年级"
    else:
        new_val, label = clean_district(find_district(question) or ""), "区 / 县"
    if answer.startswith("按我刚说的"):
        slots[field] = new_val + "（本会话）"
        ctx[field] = new_val
        trace.append({"code": "S-05", "text": "冲突裁决：本会话按「%s」作答，档案仍为「%s」，未修改" % (
            new_val, old or "未填")})
    elif answer.startswith("按档案"):
        slots[field] = old + "（以档案为准）"
        trace.append({"code": "S-05", "text": "冲突裁决：%s 按档案「%s」，本次提到的值不采用" % (
            label, old or "未填")})
    else:
        slots[field] = "%s（本次）/ %s（档案）" % (new_val, old or "未填")
        trace.append({"code": "S-05", "text": "冲突未裁决：%s 两种取值都保留，回答需分别说明" % label})


ASK_TOTAL_MAX = 5  # 一次最多问 5 条：再多家长就不填了，等于没问


def plan_clarify(intent, question, child, answered=None, llm_ask=None):
    """生成本轮追问，一次问够。

    追问完全由模型出（INTENT_SYS 八原则：冲突最优先、只问决策、anchor 锚点、
    依赖排序、专家视角），代码只保留两类职责：

    1. 机械校验——在 _parse_ask 里做完了（格式/锚点/去重/条数），这里只做
       模型条目与冲突条目之间的去重；
    2. 冲突兜底——「一句话改档案」是红线，不能押注模型不漏检：
       模型问过冲突（_similar_label 兜得住「档案里…海淀区…」这类措辞差异）
       就不重复，模型漏了而代码检出冲突时，补发一条固定话术的裁决问。
       冲突条目允许超出 ask_max，但总量不超过 ASK_TOTAL_MAX。

    已退役、职责移交提示词的手写规则：ask_tense（时间错位）、ask_money
    （预算口径）、ask_from_intent（premises 前提集 + scope 词表）、
    专家必填槽位硬下发表单（judge_slots 的 missing 只进响应不再进表单）。
    """
    learned = dict((child or {}).get("learned") or {})
    for k in (answered or ()):
        learned.setdefault(k, {"v": ""})

    limit = min(ASK_TOTAL_MAX, int((intent or {}).get("ask_max") or 3))
    fields, used = [], set()
    for a in (llm_ask or []):
        if len(fields) >= limit:
            break
        if a.get("key") in used or a.get("key") in learned or _dup_field(a, fields):
            continue
        # 和已收下的追问撞车（「孩子具体是什么表现」vs「孩子最让您头疼的具体表现」）
        if any(_similar_label(a["label"], f.get("label")) for f in fields):
            continue
        fields.append(a)
        used.add(a["key"])

    # 冲突兜底（红线，允许超出类型配额）
    out = list(fields)
    for f in ask_conflict(question, child, answered or ()):
        if len(out) >= ASK_TOTAL_MAX:
            break
        if f["key"] in used or _dup_field(f, out):
            continue
        if any(_similar_label(f["label"], x.get("label")) for x in out):
            continue
        out.append(f)
        used.add(f["key"])
    return out


def slot_value(slot, question, child):
    """顺序：可推算的字段先算 → 这句话里说的 → 档案里记录过的。"""
    dv = derived_slot_value(slot, question, child)
    if dv:
        return dv, "derived"
    val, src = slot_from_question(slot, question, child)
    if val:
        return val, src
    lv = ((child.get("learned") or {}).get(slot["key"]) or {}).get("v")
    if lv:
        return lv, "learned"
    return None, None


def judge_slots(agent, question, child, cfg=None):
    """槽位判定。返回 (slots, missing, trace, ctx)。

    ctx 是本轮从对话里得到的值，只作本次会话的上下文，不回写档案。
    档案（child）在本函数里只读，一个字都不改。
    cfg 里的 routing.universal_slots（如年级）是跨专家通用槽位，追加到专家槽位之后，
    key 重复时专家槽位优先。
    """
    slots, missing, trace, ctx = {}, [], [], {}
    agent_slots = agent.get("slots") or []
    seen = {s["key"] for s in agent_slots}
    universal = [u for u in ((cfg or {}).get("routing") or {}).get("universal_slots", [])
                 if u.get("key") not in seen]
    for s in list(agent_slots) + universal:
        if s["key"] == "country" and not any(w in question for w in COUNTRY_WORDS):
            trace.append({"code": "S-02", "text": "槽位「目标国家或地区」与本题无关，不注入"})
            continue
        val, src = slot_value(s, question, child)
        if val:
            if src == "derived":
                slots[s["key"]] = val + "（按年级推算）"
                trace.append({"code": "S-02", "text": "槽位「%s」按%s推算为 %s，不问人" % (
                    s["label"], child.get("grade") or "年级", val)})
            elif src == "learned":
                slots[s["key"]] = val + "（档案已记录）"
                trace.append({"code": "S-02", "text": "槽位「%s」已记录在档案，不再追问" % s["label"]})
            elif src == "profile":
                slots[s["key"]] = val
                trace.append({"code": "S-02", "text": "槽位「%s」取自档案（%s）" % (s["label"], "按区县执行" if s["key"] == "district" else "无需追问")})
            else:
                slots[s["key"]] = val
                ctx[s["key"]] = val
                trace.append({"code": "S-02", "text": "槽位「%s」本次取 %s（本会话上下文，不写档案）" % (
                    s["label"], val)})
        elif s.get("required"):
            missing.append(s)
            trace.append({"code": "S-02", "text": "槽位「%s」%s → 是否追问由模型按本题判断，不硬下发表单" % (
                s["label"], "本次未提及" if not USE_PROFILE else "档案无记录")})
        else:
            trace.append({"code": "S-02", "text": "槽位「%s」缺失但非必需，不打断作答" % s["label"]})
    return slots, missing, trace, ctx


def clean_district(text):
    """把「北京市海淀区」这类前缀去掉，只留区县名。"""
    out = text
    for c in CITY_WORDS:
        if out.startswith(c) and len(out) > len(c) + 1:
            out = out[len(c):]
            break
    while out[:1] in ("市", "省"):  # 城市后缀「市」也一并去掉
        out = out[1:]
    return out


def detect_updates(question, child):
    """找出「本次提问与档案不一致」的字段。只报告，不写入。

    原来这里是直接写回档案的（注释还写着「以本次为准」），结果是家长问一句
    「现在高二了」就把三年级的档案改成高二，后续所有推算跟着错。
    写入权限见 WRITE_POLICY：问题里提到的一律不落档，只作本轮事实。
    """
    out = []
    # 档案关闭时没有可比对的旧值，硬比会把「家长说高一」判成冲突并追问
    # 「档案里记的是未填，按哪个算」——荒谬追问，直接短路。
    if not USE_PROFILE:
        return out
    g = guess_grade(question)
    if g and g != (child.get("grade") or ""):
        out.append({"key": "grade", "label": "就读年级", "value": g,
                    "old": child.get("grade") or "", "from": "本次提问", "conflict": True})
    d = find_district(question)
    if d:
        d = clean_district(d)
        if d and d != (child.get("district") or ""):
            out.append({"key": "district", "label": "区 / 县", "value": d,
                        "old": child.get("district") or "", "from": "本次提问", "conflict": True})
    return out


# ---------------------------------------------------------------- RAG
def fill_tpl(obj, q):
    if isinstance(obj, str):
        return obj.replace("{query}", q)
    if isinstance(obj, list):
        return [fill_tpl(x, q) for x in obj]
    if isinstance(obj, dict):
        return {k: fill_tpl(v, q) for k, v in obj.items()}
    return obj


def get_path(obj, path):
    if not path:
        return None
    cur = obj
    for p in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(p)
        elif isinstance(cur, list) and p.isdigit():
            idx = int(p)
            cur = cur[idx] if idx < len(cur) else None
        else:
            return None
    return cur


def first_list(obj, depth=0):
    if depth > 4:
        return None
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for v in obj.values():
            found = first_list(v, depth + 1)
            if found is not None:
                return found
    return None


def normalize_items(items, field_map):
    out = []
    for i, it in enumerate(items[:8]):
        if isinstance(it, dict):
            def g(k):
                v = it.get(field_map.get(k) or k)
                return v

            content = g("content") or g("text") or g("chunk") or ""
            out.append({
                "id": i + 1,
                "title": str(g("title") or g("name") or "片段 %d" % (i + 1)),
                "content": str(content)[:800],
                "source": str(g("source") or g("url") or g("file") or ""),
                "year": str(g("year") or "")[:4],
                "publish_date": str(g("publish_date") or g("date") or ""),
                "org": str(g("org") or g("publisher") or ""),
                "doc_no": str(g("doc_no") or g("code") or ""),
            })
        else:
            out.append({"id": i + 1, "title": "片段 %d" % (i + 1), "content": str(it)[:900], "source": "", "year": "", "publish_date": "", "org": "", "doc_no": ""})
    return out


def mock_evidence(question):
    if any(w in question for w in ["入学", "升学", "派位", "政策", "学区", "划片", "小升初", "摇号", "招生"]):
        return [
            {
                "id": 1,
                "title": "北京市义务教育阶段入学工作意见（2026）",
                "content": "2026 年北京市义务教育阶段入学继续实行免试就近入学。小学入学按登记入学为主、单校划片与多校划片相结合；初中入学采取登记入学、对口直升、派位入学等方式。非本市户籍适龄儿童少年入学，其父母或其他法定监护人须持在京务工就业材料、在京实际住所居住材料、全家户口簿、北京市居住证，到居住地所在街道办事处或乡镇人民政府参加入学资格审核，通过后进入入学程序。信息采集时间为当年 5 月 6 日至 5 月 31 日。",
                "source": "mock://jw.beijing.gov.cn",
                "year": "2026",
                "publish_date": "2026-04-18",
                "org": "北京市教育委员会",
                "doc_no": "京教基二〔2026〕3 号",
            },
            {
                "id": 2,
                "title": "海淀区 2026 年初中入学工作实施细则",
                "content": "海淀区 2026 年初中入学坚持免试就近原则。登记入学与派位入学相结合：符合条件的小学毕业生可填报登记入学意向，报名人数超过招生计划的，以派位方式录取。具有海淀区学籍的小学毕业生，按学籍所在片区参加派位；跨区回海淀升学的，需在规定时间内办理回区手续。公办寄宿学校招生计划较上年压减，民办学校与公办学校同步招生、同步录取。",
                "source": "mock://hd.bjedu.cn",
                "year": "2026",
                "publish_date": "2026-05-09",
                "org": "海淀区教育委员会",
                "doc_no": "海教发〔2026〕11 号",
            },
            {
                "id": 3,
                "title": "义务教育入学常见问题（2025 年版）",
                "content": "关于非本市户籍儿童入学：需提供的材料包括务工就业材料、实际住所居住材料、全家户口簿、北京市居住证。各区对社保缴纳年限、居住年限的要求不完全一致，以各区细则为准。回户籍地入学需在户籍所在区县办理，具体流程咨询当地教育行政部门。",
                "source": "mock://jw.beijing.gov.cn/faq",
                "year": "2025",
                "publish_date": "2025-04-20",
                "org": "北京市教育委员会",
                "doc_no": "",
            },
        ]
    if any(w in question for w in ["特长", "竞赛", "白名单", "编程", "信息学", "机器人", "科技"]):
        return [
            {
                "id": 1,
                "title": "2026 年面向中小学生的全国性竞赛活动名单（白名单）解读",
                "content": "白名单赛事每年由教育部公布，2026 年名单共 39 项。与科技特长相关的包括全国青少年科技创新大赛、全国中小学信息技术创新与实践大赛、世界机器人大赛青少年组等。白名单赛事结果不作为中小学招生入学依据，但可作为学生综合素质评价的材料。参赛应以兴趣与能力发展为目的，不宜以升学加分为唯一目标。",
                "source": "mock://moe.gov.cn",
                "year": "2026",
                "publish_date": "2026-02-26",
                "org": "教育部",
                "doc_no": "",
            },
            {
                "id": 2,
                "title": "科技特长生的培养节奏：从兴趣到竞赛的三年路径",
                "content": "小学阶段以兴趣启蒙与基础工具为主，建议每周固定 2—3 小时的项目式练习；进入初中后可按「一项主攻 + 一项辅助」收敛，主攻方向应能持续产出作品或参赛记录。信息学方向需注意：入门以逻辑与算法思维为主，不建议过早追求难度；一般建议在掌握一门语言基础后，再进入算法训练。",
                "source": "mock://internal/curriculum",
                "year": "",
                "publish_date": "2026-06-11",
                "org": "启程教研",
                "doc_no": "",
            },
        ]
    if any(w in question for w in ["留学", "出国", "国际", "雅思", "托福"]):
        return [
            {
                "id": 1,
                "title": "主流留学目的地本科申请要素对比",
                "content": "美国本科申请为综合评估，核心要素包括高中成绩单（GPA）、语言成绩、标化考试（部分学校可选）、课外活动与文书。英国本科通过 UCAS 申请，更看重学术成绩与专业相关度，通常需要预科或 A-Level/IB 成绩。加拿大与澳大利亚对高考成绩的接受度较高，部分院校可用高考成绩直接申请。各国签证与资金证明要求不同，需提前 12—18 个月规划。",
                "source": "mock://internal/abroad",
                "year": "2026",
                "publish_date": "2026-03-02",
                "org": "启程教研",
                "doc_no": "",
            }
        ]
    return [
        {
            "id": 1,
            "title": "小学中年级注意力发展的年龄特点",
            "content": "8—10 岁儿童的持续注意力时长通常在 20—25 分钟左右，超过这个时长出现走神属于正常生理现象，不等于注意力缺陷。判断是否需要专业评估，关键看两点：是否只在特定场景（如写作业）出现，而在感兴趣的活动（如搭积木、看课外书）中能持续投入；以及是否持续半年以上并影响学业与社交。",
            "source": "mock://internal/dev-psych",
            "year": "2025",
            "publish_date": "2025-09-15",
            "org": "启程教研",
            "doc_no": "",
        },
        {
            "id": 2,
            "title": "作业拖拉的常见成因与分段干预",
            "content": "作业拖拉通常不是态度问题，常见成因包括：任务启动困难（不知道从哪开始）、任务颗粒度过大（一项作业看起来像一座山）、时间感缺失（对 30 分钟有多长没有概念）、以及完成后被追加任务（做得快反而被加练）。干预上优先做任务切分与启动动作设计，其次才是时间管理工具。",
            "source": "mock://internal/learning",
            "year": "",
            "publish_date": "2026-01-08",
            "org": "启程教研",
            "doc_no": "",
        },
        {
            "id": 3,
            "title": "错题归类的四象限方法",
            "content": "把错题按「会不会」和「细不细」两个维度分成四类：会而错（熟练度与检查习惯问题）、不会但看得懂（理解不牢）、完全不会（知识缺口）、看不懂题（阅读与审题问题）。四类对应完全不同的干预动作，混在一起刷题效率最低。建议每周固定一次 20 分钟的归类，只归类不讲题。",
            "source": "mock://internal/method",
            "year": "",
            "publish_date": "2025-11-20",
            "org": "启程教研",
            "doc_no": "",
        },
    ]


def rag_search(question, cfg, rid=None):
    rag = cfg.get("rag", {})
    if not rag.get("enabled") or not rag.get("url"):
        return mock_evidence(question), "mock"
    try:
        body = json.dumps(fill_tpl(rag.get("request_template") or {"query": "{query}"}, question), ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        headers.update(rag.get("headers") or {})
        req = urllib.request.Request(rag["url"], data=body, headers=headers, method=rag.get("method", "POST"))
        with urllib.request.urlopen(req, timeout=rag.get("timeout", 30)) as resp:
            raw = json.loads(resp.read().decode("utf-8", "ignore"))
        arr = get_path(raw, rag.get("response_path")) if rag.get("response_path") else None
        if not isinstance(arr, list):
            arr = first_list(raw) or []
        return normalize_items(arr, rag.get("field_map") or {}), "rag"
    except Exception as exc:
        LOG.warning("[%s] [rag] 调用失败：%s: %s | 已降级为内置示例资料", rid or "-", type(exc).__name__, exc)
        return mock_evidence(question), "mock-fallback"


# ---------------------------------------------------------------- 时效闸门
POLICY_WORDS = ["入学", "升学", "政策", "派位", "学区", "划片", "招生", "报名", "录取", "摇号", "中考", "小升初", "选科", "志愿"]


def validity_gate(question, evidence):
    target = None
    m = re.search(r"(20\d{2})\s*年", question)
    if m:
        target = int(m.group(1))
    years = []
    for e in evidence:
        y = e.get("year") or ""
        y = re.sub(r"\D", "", str(y))[:4]
        if not y:
            mm = re.search(r"(20\d{2})\s*年", e.get("content", ""))
            y = mm.group(1) if mm else ""
        if y:
            years.append(int(y))
    is_policy = any(w in question for w in POLICY_WORDS)
    if not is_policy:
        return {"status": "skip", "target": target, "years": sorted(set(years)), "is_policy": False}
    if not target:
        return {"status": "no-target", "target": None, "years": sorted(set(years)), "is_policy": True}
    if not years:
        return {"status": "unknown", "target": target, "years": [], "is_policy": True}
    newest = max(years)
    if target in years:
        return {"status": "pass", "target": target, "years": sorted(set(years)), "is_policy": True}
    if target > newest:
        return {"status": "blocked", "target": target, "newest": newest, "years": sorted(set(years)), "is_policy": True}
    return {"status": "partial", "target": target, "newest": newest, "years": sorted(set(years)), "is_policy": True}


GATE_TEXT = {
    "blocked": "{target} 年的政策目前还没有发布，最新可查的是 {newest} 年。下面先按 {newest} 年的口径讲清楚，等正式文件出来再对一遍差异。",
    "unknown": "检索到的资料没有标注发布年份，无法做时效校验，下面的内容请以官方文件为准。",
    "partial": "目标年份是 {target} 年，检索资料最新到 {newest} 年，可能有未覆盖的年度调整。",
}


# ---------------------------------------------------------------- 提示词
def disclaimer_for(question, agent):
    if any(w in question for w in ["多动症", "自闭", "抑郁", "焦虑", "诊断", "吃药", "抽动", "智力"]):
        return "MEDICAL"
    if agent["id"] == "admission" or any(w in question for w in POLICY_WORDS):
        return "POLICY"
    return "GENERAL"


DISCLAIMER_TEXT = {
    "MEDICAL": "以上内容不构成任何诊断或医疗建议。是否需要评估必须由医生判断，请前往正规医院儿童心理科或儿童保健科就诊。",
    "POLICY": "政策具有时效性与区域差异，具体以当年当地教育行政部门发布的正式文件为准。",
    "GENERAL": "以上为通用建议，不构成决策依据，请结合孩子实际情况调整。",
}


def profile_facts(child, question="", grade_text=None):
    """给模型看的档案事实：换算好的时间轴 + 有值的结构化字段。

    原来这里直接 json.dumps 整个 child，模型只看到 grade:「三年级」，
    自己拿年级去减高考，实测算出「距高考 5-6 年」（实际 10 年）。
    年份换算必须在代码里做完，模型只负责引用。

    两处按题过滤，都是踩过坑的：
    1. 时间轴按本轮生效年级算（家长说高一就按高一），不按档案年级；
    2. 意向国家 / 预算只在问题涉及出境、费用时才给——档案里的旧意向
       一旦无条件进提示词，模型就会把「高一插班」答成「去香港新加坡读高中」。
    """
    q = question or ""
    lines = [child_brief(child, grade_text)]
    extra = {}
    for k in ("scores", "intention", "potential"):
        v = child.get(k)
        if isinstance(v, dict):
            v = dict(v)  # 浅拷贝，过滤时不能改到共享的档案对象
            if k == "intention":
                if v.get("country") and q and not any(w in q for w in COUNTRY_WORDS):
                    v.pop("country", None)
                if v.get("invest") and q and not any(w in q for w in BUDGET_WORDS):
                    v.pop("invest", None)
            v = {kk: vv for kk, vv in v.items() if vv}
            if v:
                extra[k] = v
        elif isinstance(v, str) and v:
            extra[k] = v
    if extra:
        lines.append(json.dumps(extra, ensure_ascii=False))
    return "\n".join(lines)


def build_messages(question, agent, child, slots, evidence, gate, kind, intent=None, history=None):
    # 槽位用中文标签给模型看：传 country/grade 这种英文 key，模型会当变量名而不是事实
    label_of = {s["key"]: (s.get("label") or s["key"]) for s in (agent.get("slots") or [])}
    label_of.setdefault("grade", "孩子现在的年级")
    slot_lines = "\n".join("- %s：%s" % (label_of.get(k, k), v) for k, v in slots.items()) or "- 无额外补充信息"
    ev_lines = []
    for e in evidence:
        meta = "；".join([x for x in [e.get("org"), e.get("doc_no"), (e.get("publish_date") or "")] if x])
        ev_lines.append("[%d] %s%s\n%s" % (e["id"], e["title"], ("（%s）" % meta) if meta else "", e["content"]))
    ev_block = "\n\n".join(ev_lines) or "（无检索结果）"

    gate_rule = ""
    if gate.get("status") == "blocked":
        gate_rule = (
            "\n【时效硬约束】用户询问 %s 年政策，但检索资料最新只到 %s 年。你必须："
            "①开头明确说明 %s 年政策尚未发布；②只以 %s 年政策口径陈述，且每处都注明是 %s 年；"
            "③禁止把旧年份内容改标为新年度；④禁止编造人数、比例、文号等精确数字。\n"
            % (gate.get("target"), gate.get("newest"), gate.get("target"), gate.get("newest"), gate.get("newest"))
        )

    medical_rule = ""
    if kind == "MEDICAL":
        medical_rule = (
            "\n【医疗边界】不得给出任何诊断倾向或用药建议。无论骨架如何，以下要素必须全部出现（顺序可调）："
            "先降温（不要急着贴标签）→ 非医学分流（睡眠 / 视力 / 任务难度 / 运动量）→ "
            "鉴别指标（是否只在特定场景、是否持续半年以上）→ 明确转介并指定科室 → 说明就诊前可以准备什么。"
            "必须包含原句「这个评估必须由医生做，我不能替您判断」。\n"
        )

    # 档案开关决定两件事：是否给档案事实，以及第 12/13 条规则怎么写。
    # 关闭时不是「留空让模型自己猜」，而是明确禁止假定——空档案最危险的地方
    # 就是模型会顺手补一个「三年级 / 北京」然后整篇按它推。
    if USE_PROFILE:
        profile_rule = (
            "12. 【本次已知信息】与【孩子档案】冲突时以本次为准，并在第一句写明「按您说的 X 算」；两者一致时不要写这句话，直接答题。标注「按年级推算」的是推算值，不得当成家长确认过的事实，也不得据此编造具体年份的政策细节。\n"
            "13. 学段换算只引用【孩子档案】里「时间轴」给出的年份和年数，禁止自己拿年级去折算年份。档案没给时间轴时，只写「小学阶段」「初中阶段」这类学段说法，不写具体还有几年。\n"
        )
        profile_block = "【孩子档案】\n%s\n\n" % profile_facts(
            child, question, effective_grade(child, question, slots))
    else:
        profile_rule = (
            "12. 你没有孩子档案，也没有任何默认学段。家长原话和【本次已知信息】里没提到的年级、区县、预算、目标国家，"
            "一律不得当成已知事实写进答案，也不得据此改写问题的前提。直接针对家长问的那件事作答。\n"
            "13. 只有家长明确说了年级，才可以写「还有几年」「哪一年高考」这类推算；没说就只写「小学阶段」"
            "「初中阶段」这类学段说法，禁止自己先假定一个年级再往下折算。\n"
        )
        profile_block = ""

    system = """你在给家长写一份拿走就能执行的方案，不是写科普文章，也不是聊天。
你是「{name}」，负责{persona}。服务对象是中小学生家长。

【统一要求】
1. 结论前置：第一句话就是答案，开头整段不超过 60 字。不要复述问题，不要用「这个问题问得好」「我们来分析一下」「希望对您有帮助」「综上所述」这类过渡句，一句都不要。
2. 明确站队：能推荐就写「建议直接选 X」「优先 X」。不要用「各有千秋」「因人而异」「取决于」来代替结论。信息不足时基于已知部分给出倾向，并说明这是倾向而非定论。
3. 每条建议必须落到可执行动作：做什么、多久做一次、怎么判断有没有效。禁止「多鼓励」「要耐心」「循序渐进」这类空话。
4. 参数要具体：年龄、周期、频率、金额给区间或量级。没有资料支撑的数字，写「这一项我没有可靠来源，以机构当期简章为准」，禁止编造人数、比例、文号、排名。
5. 引用资料时在句末标 [1][2]，编号必须对应下方参考资料；没有支撑的判断写「这部分我没有可靠依据」。
6. 只用 Markdown 二级标题，禁止三级标题；章内用「- 」列表和 **加粗** 组织；需要并列比较参数时用表格。
7. 只允许使用 ✅ 和 ❌ 两个语义标记（用于正反对照的章节标题与列表项），其余任何 emoji、数字锚点（1️⃣ 之类）和装饰性符号一律不用。
8. 不承诺提分或见效时间；不做诊断、不给用药建议；政策类结论以官方当年发布为准。
9. 不要自称 AI，不要解释自己的输出格式。
10. 政策类讲变化时用「原来……现在……」的对比句式；有时间节点用两列表格（时间 | 事项）。
11. 「先做一件事」「给您的提醒」「下一步可以问」各只能出现一次，必须处在骨架规定的位置，正文各章内不得再出现同名或同义章节。「给您的提醒」只写时效提示与免责；邀请家长补充信息的职能由「下一步可以问」承担。
{profile_rule}14. 不解释自己的取舍，也不引用规则原话：正文里不出现「仅当……时适用」「按规范只写 2 个」「受字数限制」这类句子，只写结论本身。
15. 首段结论必须落在家长问的那个对象上，不许换成一个相邻概念：问香港大学就答香港大学，不许答成内地自主招生、内地单列计划或泛泛的「出国留学」。
16. 家长已经说了年级时，那个年级之前的升学节点已经过去了：高一不安排「补中考」，初中不安排「小升初」。只谈当前年级之后的事，把过去的节点写成待办就是错答案。
17. 如果对话里给了本次会话的前几轮，只回答最后一问；家长前几轮说过的信息直接沿用，不要重复问，也不要把前几轮的问题再答一遍。
{intent_block}{gate_rule}{medical_rule}
{profile_block}【本次已知信息】
{slots}

【参考资料】
{evidence}
""".format(
        name=agent["name"],
        persona=agent["persona"],
        intent_block=intent_block(intent),
        gate_rule=gate_rule,
        medical_rule=medical_rule,
        profile_rule=profile_rule,
        profile_block=profile_block,
        slots=slot_lines,
        evidence=ev_block,
    )
    # 本次会话的前几轮：只带问答文本，不带档案。截断是为了控 token——
    # 家长要的是「接着刚才说」，不是把整段历史重放一遍。
    msgs = [{"role": "system", "content": system}]
    for h in (history or [])[-6:]:
        q = (h.get("q") or "").strip()[:200]
        a = (h.get("a") or "").strip()[:300]
        if q:
            msgs.append({"role": "user", "content": q})
        if a:
            msgs.append({"role": "assistant", "content": a})
    msgs.append({"role": "user", "content": question})
    return msgs


# ---------------------------------------------------------------- Mock 回答
def mock_answer(question, agent, child, slots, evidence, gate, kind):
    grade = child.get("grade") or "小学中年级"
    loc = loc_of(child) or "您所在区县"
    gate_head = ""
    if gate.get("status") == "blocked":
        gate_head = GATE_TEXT["blocked"].format(target=gate["target"], newest=gate["newest"]) + "\n\n"
    elif gate.get("status") == "unknown":
        gate_head = GATE_TEXT["unknown"] + "\n\n"

    if kind == "MEDICAL":
        body = """## 一、先别急着往「多动症」上想

您担心的这些表现，在{grade}这个阶段很常见。注意力本身是发育中的能力，8—10 岁孩子持续专注 20—25 分钟属于正常区间，超过这个时长开始走神，是生理现象，不是病症 [1]。

真正需要区分的是「场景特异性」：如果孩子只在写作业时坐不住，而在搭积木、看课外书、拼模型时能安静投入半小时以上，那更可能是任务设计问题，而不是注意力缺陷。

## 二、先排查四个非医学因素

- **睡眠**：{grade}建议 9—11 小时。连续一周少于 9 小时，第二天的专注表现会明显下滑。
- **视力**：看不清黑板或课本，孩子会用「动来动去」来回避阅读任务。半年内没查过视力，先去查一次。
- **任务难度**：任务超出能力区间（太难或太简单）都会导致逃离行为。观察他走神前那一道题是不是卡住了。
- **运动量**：每天户外活动不足 1 小时的孩子，静坐任务的耐受度普遍更差。

## 三、两个可以自己做的鉴别指标

1. 是否**只在特定场景**出现（写作业坐不住，玩喜欢的项目能坐住）——是，则偏向任务与环境因素。
2. 是否**持续半年以上**，且同时在学业和社交两个场景都造成困难——是，则需要专业评估。

## 四、什么时候去医院、挂什么科

如果上面两条都指向「是」，去正规医院的**儿童心理科**或**儿童保健科**。就诊前准备好三样东西：近三个月的作业记录（含开始与结束时间）、老师反馈、家庭作息表。这个评估必须由医生做，我不能替您判断。

## 先做一件事

今晚记录一次作业：从坐下到第一次离开座位，用手机记下准确时间。明天同一时间再记一次。两次数据比任何描述都管用。

## 给您的提醒

我没有看到孩子的实际表现，以上只能帮您把问题分分类。如果您愿意补充「老师在学校有没有类似反馈」和「最近睡眠时长」，我可以把排查顺序再调准一些。"""
        body = body.format(grade=grade)
    elif agent["id"] == "admission":
        body = """## 一、先确认您属于哪一类入学对象

{loc}的入学流程按「户籍 + 房产 + 学籍」三条线分流，先对号入座，后面的步骤才不会走错：

- **本区户籍、有房产**：按划片登记入学，材料以户口簿与房产证为主。
- **本区户籍、无房产**（含三代同户、集体户）：多数区按户籍所在地统筹安排，需提供实际居住证明。
- **非本区户籍、有房产**：按房产所在地登记，部分区要求社保或居住年限。
- **非本地户籍**：需先通过入学资格审核，材料包括务工就业材料、实际住所居住材料、全家户口簿、居住证 [1]。

## 二、时间节点（按往年节奏准备）

| 时间 | 要做的事 |
|---|---|
| 4 月中下旬 | 市级入学意见发布，确认当年是否调整 |
| 5 月上旬 | 信息采集开放，务必在窗口期内完成 [1] |
| 5 月中下旬 | 区级细则发布，看清本区材料清单 |
| 6 月 | 登记入学 / 派位志愿填报 |
| 7 月上旬 | 录取结果与报到 |

## 三、非本地户籍要特别留意的三件事

1. **材料连续性**：社保与居住证多数区要求连续缴纳，断月可能直接失去资格，先查近 12 个月记录。
2. **居住地与房产一致性**：实际居住地址与居住证地址不一致，是最常见的退回原因。
3. **审核主体在街道**：资格审核由居住地街道办或乡镇政府受理，不是直接去教委 [1]。

## 四、派位规则怎么理解

派位不是「随机分配」，而是「先填志愿、再按志愿派位」。热门校报名人数超过计划时触发派位，所以志愿顺序本身就是策略：第一志愿冲、第二志愿稳、第三志愿保 [2]。

## 先做一件事

打开手机备忘录，把「户口簿首页 + 房产证 / 租房合同 + 居住证 + 近 12 个月社保记录」四样材料拍照归档，缺哪样今天就能看出来。

## 给您的提醒

各区细则差异很大，尤其材料年限与派位规则，需要以{loc}当年发布的细则为准。如果您告诉我具体是哪个街道、孩子当前学籍在哪个区，我可以把流程再收窄一层。"""
        body = body.format(loc=loc)
    elif agent["id"] == "talent":
        body = """## 一、先分清「真特长」和「看起来像特长」

判断标准只有一条：**孩子是否愿意在没有外部压力时主动做这件事**。愿意，才谈培养路径；不愿意，先做兴趣试探，不要直接进赛道。

{grade}阶段可走的方向，按升学可用度排序：

- **科技 / 信息学**：路径最清晰，白名单赛事可查，但需要长期投入 [1]。
- **学科竞赛**：对天赋与训练强度要求最高，适合学有余力的孩子。
- **艺术 / 体育**：特长招生通道在收窄，更多作为综合素质材料，不宜作为唯一升学路径。

## 二、三年培养节奏（以科技方向为例）

| 阶段 | 重点 | 可验证产出 |
|---|---|---|
| 第 1 年 | 工具与基础，每周 2—3 小时固定项目练习 | 完成 3—5 个完整小作品 |
| 第 2 年 | 收敛到一项主攻，开始参加区级 / 市级赛事 | 1—2 次参赛记录 [2] |
| 第 3 年 | 冲击白名单赛事，同时保证学业不塌 | 省级以上奖项或完整项目集 |

## 三、关于白名单赛事，三句实话

1. 白名单赛事结果**不作为**中小学招生入学依据 [1]，它的价值在综合素质评价材料与能力证明。
2. 名单每年调整，2026 年为 39 项，报名前以当年名单为准。
3. 只参加名单内的赛事，名单外的「国际大赛」多数是商业赛事。

## 四、最常见的两个坑

- **过早专精**：{grade}就锁定单一赛道，一旦兴趣转移，前期投入全部沉没。建议保留一项辅助方向。
- **用竞赛替代学业**：特长通道的底层筛选仍然是学业底线，学业塌了，特长再强也走不通。

## 先做一件事

这周末让孩子自己挑一个方向，做一个 2 小时能完成的小项目（一个简单程序、一幅画、一次小实验）。观察他在过程中是否主动查资料——这是兴趣真伪最便宜的测试。

## 给您的提醒

特长规划高度依赖孩子的真实反馈和本地招生政策，我这里给的是通用节奏。如果您告诉我孩子目前具体在学什么、学了多久，我可以把这一年的安排排到月。"""
        body = body.format(grade=grade)
    elif agent["id"] == "abroad":
        body = """## 一、先定国家，再谈规划

不同国家的申请逻辑差异极大，先锁定目的地，后面的时间表才有意义 [1]：

- **美国**：综合评估，GPA + 语言 + 活动 + 文书，需要长期背景积累。
- **英国**：学术导向，看重专业相关度，通常需要 A-Level / IB 或预科。
- **加拿大 / 澳大利亚**：对高考成绩接受度高，部分院校可凭高考直申。

## 二、时间倒推（以本科入学为目标）

| 阶段 | 关键动作 |
|---|---|
| 提前 18 个月 | 确定国家与专业方向，开始语言备考 |
| 提前 12 个月 | 语言出分，启动背景提升（科研 / 竞赛 / 实习） |
| 提前 9 个月 | 确定选校清单（冲刺 / 匹配 / 保底三档） |
| 提前 6 个月 | 文书打磨、推荐人沟通、材料公证 |
| 提前 3 个月 | 递交申请、准备面试、资金证明 |

## 三、预算要按「全周期」算，不是按学费算

学费之外还要算住宿、保险、机票与汇率波动。多数家庭低估 20—30%。如果预算每年在 20 万以内，英国与澳洲的部分院校会紧张，需要提前筛校。

## 先做一件事

今晚做一张表：目标国家 × 每年总预算 × 孩子当前语言水平。三个字段填不满，说明现在最该做的不是选校，是把语言成绩先测出来。

## 给您的提醒

留学政策与签证要求变化频繁，我这里给的是通用框架，具体院校要求以官网当年公告为准。如果您告诉我目标国家和孩子年级，我可以把时间表精确到月。"""
    elif agent["id"] == "career":
        body = """## 一、{grade}阶段的职业探索，目标不是「定职业」

这个阶段真正要建立的是三件事：知道世界上有哪些工作、知道自己对哪类事情有耐心、知道自己的能力偏哪边。定具体职业太早，反而会限制选择。

## 二、用「三类任务」做低成本试探

让孩子各做一次，观察哪类任务他能持续投入 40 分钟以上：

- **动手 / 工程类**：拆装、搭建、编程小项目。
- **数理 / 逻辑类**：推理题、数据分析小任务。
- **语言 / 人文类**：写作、辩论、资料整理。

投入时长比「他说喜欢什么」可靠得多——孩子说喜欢，往往只是喜欢那个职业的光环。

## 三、职业认知要拆到「日常」层面

「医生」不是一个整体：急诊、影像、病理的日常工作完全不同。带孩子了解职业时，问三个问题：这个人一天在做什么？最难的部分是什么？什么性格的人做起来最痛苦？

## 先做一件事

这周找一位您身边的亲友，让孩子问他一个问题：「您工作中最无聊的部分是什么？」答案比任何职业介绍都真实。

## 给您的提醒

职业兴趣会随年龄大幅变化，{grade}的结论只作参考。如果您告诉我孩子平时主动花时间最多的事情，我可以把方向收窄。"""
        body = body.format(grade=grade)
    else:
        body = """## 一、先把问题说清楚

您的问题比较笼统，我按{grade}的普遍情况给一个通用框架，您对照着看哪一条最像。

## 二、三个最常见的抓手

- **任务切分**：把「写作业」拆成 3 个 15 分钟的小段，每段结束给 3 分钟自由时间 [2]。
- **启动动作**：固定一个 30 秒的开场仪式（收桌面、摆文具、说一句「开始」），降低启动阻力。
- **完成即结束**：做完不再追加任务，否则孩子会学会「做得快=做得更多」。

## 三、一周观察法

连续 5 天记录三个数据：开始时间、实际专注总时长、中断次数。一周后看趋势，不看单日。数据比印象可靠。

## 先做一件事

今晚只做一件事：和孩子一起把明天的作业拆成 3 段，写在便签上贴在桌前。

## 给您的提醒

以上是通用框架，落到您家孩子身上还需要具体信息。如果您告诉我他的年级、最让您头疼的一个具体场景，我可以把方案改得更贴合。"""
        body = body.format(grade=grade)

    tail = "\n\n---\n\n" + DISCLAIMER_TEXT[kind]
    return gate_head + body + tail


# ---------------------------------------------------------------- 报告
def build_report(question, agent, child, slots, evidence, gate, kind, cfg):
    brief = {k: v for k, v in child.items() if k not in ("id", "scores")} if USE_PROFILE else {}
    brief_head = ("孩子档案：%s\n" % json.dumps(brief, ensure_ascii=False)) if USE_PROFILE else ""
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
                        "content": brief_head + "家长问题：%s\n已知信息：%s\n参考资料：%s\n"
                        "请生成一份可交付的规划建议书：现状判断、目标设定、分阶段行动（3—4 个阶段）、依据说明。"
                        % (question, json.dumps(slots, ensure_ascii=False),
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
        "title": ("%s 学业规划建议书" % (child.get("name") or "孩子")) if USE_PROFILE else "学业规划建议书",
        "summary": "本报告基于当前档案信息与检索资料生成，聚焦一个核心问题，给出可执行的分阶段安排。" if USE_PROFILE
                   else "本报告基于本次提问与检索资料生成，聚焦一个核心问题，给出可执行的分阶段安排。",
        "sections": [
            {"heading": "一、现状判断", "body": ("当前档案信息为：%s。" % child_brief(child) if USE_PROFILE else "")
                                              + "本次聚焦问题：%s。已知信息：%s。" % (question, "；".join("%s=%s" % (k, v) for k, v in slots.items()) or "无额外补充")},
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


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "QichengLocal/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        msg = fmt % args
        # 只记接口调用，静态资源和 favicon 不进日志
        if "/api/" in msg:
            LOG.info("[http] %s", msg)

    # --- helpers
    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _file(self, path):
        if not os.path.isfile(path):
            self._json({"error": "not found"}, 404)
            return
        ext = os.path.splitext(path)[1].lower()
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _sse_send(self, obj):
        try:
            self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            raise

    # --- GET
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/health":
            cfg = load_config()
            return self._json({
                "ok": True,
                "llm": {
                    "enabled": bool(cfg["llm"].get("enabled")),
                    "ready": llm_ready(cfg),
                    "model": cfg["llm"].get("model"),
                    "fallback_model": (cfg["llm"].get("fallback") or {}).get("model"),
                    "fallback_ready": bool((cfg["llm"].get("fallback") or {}).get("api_key")),
                    "active": LLM_STATE.get("last_used"),
                    "cooling": time.time() < LLM_STATE.get("cooldown_until", 0),
                },
                "rag": {"enabled": bool(cfg["rag"].get("enabled")), "url": cfg["rag"].get("url")},
                "app": cfg.get("app", {}),
                "mode": "real" if (llm_ready(cfg) or cfg["rag"].get("enabled")) else "mock",
            })
        if path == "/api/profile":
            return self._json(read_json(PROFILE_PATH, {"activeId": None, "children": [], "sessions": []}))
        if path == "/api/sessions":
            return self._json(read_json(SESSION_PATH, {}))
        if path in ("/", "/index.html"):
            return self._file(os.path.join(ROOT, "index.html"))
        safe = path.lstrip("/").replace("\\", "/")
        if ".." in safe:
            return self._json({"error": "bad path"}, 400)
        return self._file(os.path.join(ROOT, safe))

    # --- POST
    def do_POST(self):
        path = self.path.split("?")[0]
        cfg = load_config()

        if path == "/api/profile":
            data = self._body()
            write_json(PROFILE_PATH, data)
            return self._json({"ok": True})

        if path == "/api/session/save":
            data = self._body()
            all_s = read_json(SESSION_PATH, {})
            sid = data.get("id") or ("s%d" % int(time.time()))
            data["id"] = sid
            all_s[sid] = data
            write_json(SESSION_PATH, all_s)
            return self._json({"ok": True, "id": sid})

        if path == "/api/rag/test":
            t = time.time()
            rid = qclog.rid()
            q = (self._body().get("query") or "北京市义务教育入学政策").strip()
            LOG.info("[%s] RAG 自检 | 查询=%s", rid, q)
            ev, src = rag_search(q, cfg, rid)
            LOG.info("[%s] RAG 自检结果 | 来源=%s | 命中=%d | %.2fs", rid, src, len(ev), time.time() - t)
            return self._json({"ok": True, "source": src, "count": len(ev), "evidence": ev})

        if path == "/api/llm/test":
            cfg2 = load_config()
            cands = llm_candidates(cfg2)
            if not cands:
                return self._json({"ok": False, "error": "没有可用的模型配置（llm.api_key / llm.fallback.api_key 为空）", "results": []})
            results = []
            for name, llm in cands:
                t = time.time()
                try:
                    txt = _complete_with(llm, [{"role": "user", "content": "只回复两个字：收到"}],
                                         max_tokens=16, temperature=0, timeout=60)
                    results.append({"name": name, "model": llm.get("model"), "ok": True,
                                    "elapsed": round(time.time() - t, 1), "reply": txt.strip()[:20]})
                except Exception as exc:
                    results.append({"name": name, "model": llm.get("model"), "ok": False,
                                    "elapsed": round(time.time() - t, 1), "error": str(exc)})
            LOG.info("模型自检：%s", [(r["name"], r["model"], r["ok"], r["elapsed"]) for r in results])
            return self._json({"ok": True, "results": results, "state": dict(LLM_STATE)})

        if path == "/api/prepare":
            t_req = time.time()
            rid = qclog.rid()
            data = self._body()
            question = (data.get("question") or "").strip()
            profile = data.get("profile") or read_json(PROFILE_PATH, {})
            child = active_child(profile)
            LOG.info("[%s] ─────── 新问题：%s", rid, question)
            # 档案关闭时不再要求先建档案：没有档案也能直接问，
            # 判定、追问、生成都只依赖这句话和本次会话里说过的信息。
            if not child and USE_PROFILE:
                LOG.warning("[%s] 拦截：未建立孩子档案", rid)
                return self._json({"error": "no_child", "message": "请先在「档案」中建立孩子信息，再来咨询。"}, 400)
            if USE_PROFILE:
                LOG.info("[%s] 档案：%s | 区县级=%s | 成绩=%s",
                         rid, child_brief(child), loc_of(child) or "缺失",
                         ",".join("%s=%s" % (k, v) for k, v in (child.get("scores") or {}).items() if v) or "未填")

            t = time.time()
            agent, how, why = route_agent(question, cfg)
            trace = [{"code": "R-01", "text": "路由「%s」→ %s（%s）" % (agent["name"], how, why)}]
            LOG.info("[%s] R-01 路由 → %s | 方式=%s | %s | %.2fs", rid, agent["name"], how, why, time.time() - t)

            # 类型判定与知识检索互不依赖，并行发出：分类多花的 1.5 秒被检索时间吸收，
            # 首字延迟不增加。判定用的小模型和生成用的主模型是两条独立调用，互不阻塞。
            t_par = time.time()
            pool = ThreadPoolExecutor(max_workers=2)
            fut_intent = pool.submit(detect_intent, question, cfg, child, agent)
            fut_rag = pool.submit(rag_search, question, cfg, rid)
            try:
                intent, intent_why = fut_intent.result()
            except Exception as exc:
                LOG.warning("[%s] T-00 判定异常：%s", rid, exc)
                intent, intent_why = None, "判定异常（%s）" % type(exc).__name__
            trace.append({"code": "T-00", "text": "问题类型：%s（%s）" % (
                intent["name"] if intent else "未启用", intent_why)})
            LOG.info("[%s] T-00 类型 | %s | %s | %.2fs", rid, (intent or {}).get("name", "未启用"),
                     intent_why, time.time() - t_par)

            t = time.time()
            slots, missing, slot_trace, ctx = judge_slots(agent, question, child, cfg)
            trace.extend(slot_trace)
            # 本会话前面几轮说过的信息：只作上下文，不回写档案。
            # 它比档案新——同一会话里家长刚说过的话，要压过档案里的旧值。
            sess_ctx = data.get("session_slots") or {}
            for k, v in sess_ctx.items():
                if not (k and v):
                    continue
                slots[k] = "%s（本会话已知）" % v
                ctx[k] = v
            for u in detect_updates(question, child):
                # 只报告，不写档：档案只能家长在档案页改
                trace.append({"code": "S-04", "text": "档案冲突：%s 档案为「%s」，本次说「%s」→ 已列入追问，档案不改" % (
                    u["label"], u["old"] or "未填", u["value"])})
                LOG.info("[%s] S-04 档案冲突 %s：%s vs %s（不写入）", rid, u["key"],
                         u["old"] or "空", u["value"])
            LOG.info("[%s] S-02 槽位 | 取得 %d 项：%s | 缺失 %d 项：%s | %.2fs",
                     rid, len(slots), json.dumps(slots, ensure_ascii=False) if slots else "-",
                     len(missing), ",".join(s["key"] for s in missing) or "-", time.time() - t)

            extra = data.get("extra_slots") or {}
            # 本会话已答过的（含上一轮追问），不再问第二遍
            answered = set(extra) | set(k for k, v in sess_ctx.items() if v)
            ask_fields = plan_clarify(intent, question, child, answered=answered,
                                      llm_ask=cached_ask(question))
            if extra:
                filled = 0
                for k, v in extra.items():
                    if not v:
                        continue
                    if k.startswith("冲突："):
                        _apply_conflict(k[len("冲突："):], v, question, child, slots, ctx, trace)
                        filled += 1
                        continue
                    slots[k] = v
                    ctx[k] = v
                    filled += 1
                missing = [s for s in missing if not extra.get(s["key"])]
                # 已经是「答完再答」这一轮，不再生成新一轮追问：追问只在作答前问一次。
                # 否则前端虽然靠 skipForm 挡住了，接口仍会返回一份空 label 的 form，
                # 日志里还会记一条「下发表单 N 项」，排查时全是假信号。
                ask_fields = []
                trace.append({"code": "S-03", "text": "家长补充 %d 项（本会话上下文，不写档案），本轮不再追问" % filled})
                LOG.info("[%s] S-03 家长补充 %d 项：%s", rid, filled, json.dumps(extra, ensure_ascii=False))

            t = time.time()
            try:
                evidence, ev_src = fut_rag.result()
            except Exception as exc:
                LOG.warning("[%s] E-04 检索异常：%s", rid, exc)
                evidence, ev_src = [], "retrieval-failed"
            finally:
                pool.shutdown(wait=False)
            trace.append({"code": "E-04", "text": "检索命中 %d 段（%s）" % (len(evidence), "本地 RAG" if ev_src == "rag" else "模拟知识库")})
            LOG.info("[%s] E-04 检索 | 来源=%s | 命中=%d 段 | 耗时=%.2fs", rid, ev_src, len(evidence), time.time() - t)
            for e in evidence:
                LOG.info("[%s]   #%d %s | 年份=%s | %d字 | %s | %s",
                         rid, e.get("id"), qclog.brief(e.get("title"), 40),
                         e.get("year") or "未标注", len(e.get("content") or ""),
                         qclog.brief(e.get("source"), 30) or "-",
                         qclog.brief(e.get("content"), 50))

            gate = validity_gate(question, evidence)
            gate_text = {
                "blocked": "目标年份 %s 晚于资料最新年份 %s → 触发降级" % (gate.get("target"), gate.get("newest")),
                "partial": "目标 %s 年，资料最新 %s 年 → 部分覆盖" % (gate.get("target"), gate.get("newest")),
                "pass": "目标年份命中资料年份 → 通过",
                "unknown": "资料未标注年份 → 无法校验",
                "no-target": "问题未指定目标年份 → 以最新资料作答",
                "skip": "非政策类问题 → 不启用时效校验",
            }.get(gate.get("status"), "")
            trace.append({"code": "V-03", "text": "时效校验：%s" % gate_text})
            LOG.info("[%s] V-03 时效 | 状态=%s | 目标年份=%s | 资料年份=%s | %s",
                     rid, gate.get("status"), gate.get("target") or "-",
                     gate.get("years") or "-", gate_text)

            kind = disclaimer_for(question, agent)
            trace.append({"code": "D-05", "text": "免责分级：%s" % {"MEDICAL": "健康类（转介 + 观察阈值）", "POLICY": "政策类（来源 + 启用年份）", "GENERAL": "一般建议"}[kind]})
            LOG.info("[%s] D-05 免责分级=%s", rid, kind)

            form = None
            if ask_fields:
                form = {
                    "title": "先确认这 %d 件事（一次问完）" % len(ask_fields),
                    "hint": "每条都给了推荐答案，点一下就能过；不确定就选「还不确定」，我不会替您填。答完直接出方案，中途不再打断。",
                    "fields": ask_fields,
                }
            for f in ask_fields:
                trace.append({"code": "P-06", "text": "追问「%s」（推荐：%s）" % (f["label"], f.get("rec") or "-")})
            LOG.info("[%s] P-06 追问 %d 项：%s", rid, len(ask_fields),
                     "；".join("%s→%s" % (f["key"], f.get("rec")) for f in ask_fields) or "不追问")

            if ctx:
                LOG.info("[%s] S-06 会话上下文 %d 项（不写档案）：%s", rid, len(ctx),
                         json.dumps(ctx, ensure_ascii=False))
            LOG.info("[%s] P-05 澄清表单=%s | 准备完成 %.2fs",
                     rid, ("下发表单 %d 项" % len(ask_fields)) if ask_fields else "不追问",
                     time.time() - t_req)

            return self._json({
                "agent": {"id": agent["id"], "name": agent["name"], "persona": agent["persona"]},
                "trace": trace,
                "slots": slots,
                "missing": [s["key"] for s in missing],
                "form": form,
                "evidence": evidence,
                "gate": gate,
                "kind": kind,
                "child_brief": child_brief(child),
                "intent": {"id": intent["id"], "name": intent["name"]} if intent else None,
                "session_context": ctx,
                "mode": "mock" if not llm_ready(cfg) else "real",
                "rag_source": ev_src,
                "suggestion": "跳过" if missing else "",
            })

        if path == "/api/chat/stream":
            t_gen = time.time()
            rid = qclog.rid()
            data = self._body()
            question = (data.get("question") or "").strip()
            agent_id = data.get("agent_id") or "general"
            slots = data.get("slots") or {}
            evidence = data.get("evidence") or []
            gate = data.get("gate") or {}
            kind = data.get("kind") or "GENERAL"
            profile = data.get("profile") or read_json(PROFILE_PATH, {})
            child = active_child(profile)
            agents = cfg["routing"]["agents"]
            agent = next((a for a in agents if a["id"] == agent_id), agents[-1])
            first_at = [None]
            out_chars = [0]
            out_text = []

            LOG.info("[%s] ─────── 生成请求 | 专家=%s | 片段=%d 条 | 网关=%s | 免责=%s",
                     rid, agent["name"], len(evidence), gate.get("status"), kind)
            intent, intent_why = detect_intent(question, cfg, child, agent)
            LOG.info("[%s] T-00 类型（生成侧）| %s | %s", rid,
                     (intent or {}).get("name", "未启用"), intent_why)
            if llm_ready(cfg):
                messages = build_messages(question, agent, child, slots, evidence, gate, kind, intent,
                                          history=data.get("history"))
                sys_len = sum(len(m.get("content") or "") for m in messages)
                ev_len = sum(len(e.get("content") or "") for e in evidence)
                _cands = llm_candidates(cfg)
                _name, _llm = _cands[0] if _cands else ("main", {})
                LOG.info("[%s] P-07 提示词 | 总 %d 字 | 其中参考片段 %d 字 | 模型=%s（%s）",
                         rid, sys_len, ev_len, _llm.get("model"),
                         "主" if _name == "main" else "备用")

            self._sse_start()
            try:
                if llm_ready(cfg):
                    try:
                        for piece in llm_stream_iter(cfg, messages):
                            if first_at[0] is None:
                                first_at[0] = time.time() - t_gen
                                LOG.info("[%s] G-08 首字到达 %.1fs", rid, first_at[0])
                            out_chars[0] += len(piece)
                            out_text.append(piece)
                            self._sse_send({"t": piece})
                    except Exception as exc:
                        LOG.warning("[%s] G-09 模型调用失败：%s", rid, exc)
                        self._sse_send({"error": "%s" % exc})
                        msg = (
                            "\n\n> **这次没能生成回答。** 模型服务返回：%s\n"
                            ">\n"
                            "> 路由、检索和依据链都已经完成并保留在上面，直接再发一次同样的问题即可重试。\n"
                            % exc
                        )
                        out_chars[0] = len(msg)
                        self._sse_send({"t": msg})
                else:
                    LOG.info("[%s] G-08 未接入模型，走本地模拟回答", rid)
                    text = mock_answer(question, agent, child, slots, evidence, gate, kind)
                    out_chars[0] = len(text)
                    out_text.append(text)
                    for i in range(0, len(text), 8):
                        self._sse_send({"t": text[i:i + 8]})
                        time.sleep(0 if FAST else 0.014)
                self._sse_send({"done": True})
                LOG.info("[%s] G-10 生成完成 | 首字=%s | 总耗时=%.1fs | 输出=%d字",
                         rid, ("%.1fs" % first_at[0]) if first_at[0] else "-",
                         time.time() - t_gen, out_chars[0])
                intent_postcheck(rid, intent, "".join(out_text))
            except (BrokenPipeError, ConnectionResetError):
                LOG.warning("[%s] G-11 客户端断开，生成中断 | 已输出=%d字 | %.1fs",
                            rid, out_chars[0], time.time() - t_gen)
            return

        if path == "/api/report":
            t_rep = time.time()
            rid = qclog.rid()
            data = self._body()
            question = (data.get("question") or "").strip()
            agent_id = data.get("agent_id") or "general"
            slots = data.get("slots") or {}
            evidence = data.get("evidence") or []
            gate = data.get("gate") or {}
            kind = data.get("kind") or "GENERAL"
            profile = data.get("profile") or read_json(PROFILE_PATH, {})
            child = active_child(profile)
            agents = cfg["routing"]["agents"]
            agent = next((a for a in agents if a["id"] == agent_id), agents[-1])
            LOG.info("[%s] ─────── 生成报告 | 专家=%s | 片段=%d 条 | 问题=%s",
                     rid, agent["name"], len(evidence), qclog.brief(question, 40))
            report = build_report(question, agent, child, slots, evidence, gate, kind, cfg)
            report["disclaimer"] = DISCLAIMER_TEXT[kind]
            report["watermark"] = cfg.get("app", {}).get("watermark", "")
            report["generated_at"] = time.strftime("%Y-%m-%d %H:%M")
            LOG.info("[%s] RPT-01 报告完成 | 标题=%s | %d 章 | 计划 %d 阶段 | %.1fs",
                     rid, qclog.brief(report.get("title"), 30), len(report.get("sections") or []),
                     len(report.get("plan") or []), time.time() - t_rep)
            return self._json({"ok": True, "report": report})

        return self._json({"error": "not found"}, 404)


def bridge_status(cfg):
    """探一下 RAG 桥接是否在线，只用于启动提示。"""
    rag = cfg.get("rag", {})
    if not rag.get("enabled") or not rag.get("url"):
        return None
    try:
        from urllib.parse import urlparse

        u = urlparse(rag["url"])
        health = "%s://%s/health" % (u.scheme or "http", u.netloc)
        with urllib.request.urlopen(health, timeout=2) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        if data.get("ok"):
            return "就绪（%d 个文件）" % (data.get("docs") or 0)
        return "加载中（稍等 20—80 秒）"
    except Exception:
        return "未启动"


class LocalServer(ThreadingHTTPServer):
    """本地单实例服务。

    不能用默认的 allow_reuse_address：Windows 上 SO_REUSEADDR 允许第二个进程
    绑同一个端口而且两边都不报错，请求被系统随机分给新旧两个实例。
    表现是「改了 config 重启后行为没变」「日志分散在两个进程里」，很难查。
    关掉之后第二个实例会正常抛 OSError，走下面「已在运行」的分支。
    """

    allow_reuse_address = False
    allow_reuse_port = False
    daemon_threads = True


def _port_busy(port):
    """端口上有没有人在听。只探测连接，不绑定，避免影响 TIME_WAIT。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def main():
    ensure_config()
    cfg = load_config()
    port = int(cfg.get("app", {}).get("port", 8777))
    if len(sys.argv) > 1 and sys.argv[1].isdigit():
        port = int(sys.argv[1])
    url = "http://127.0.0.1:%d/" % port
    server = None
    for i in range(3):
        try:
            server = LocalServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            # 端口上真有人听着 → 已经在跑了，别再起第二个。
            if _port_busy(port):
                print("端口 %d 已被占用——服务已经在运行了。" % port)
                print("直接打开：%s" % url)
                webbrowser.open(url)
                time.sleep(2)
                return
            # 没人听却绑不上：上一实例刚结束、端口还在回收，稍等重试。
            if i == 2:
                print("端口 %d 绑定失败，请稍后重试。" % port)
                return
            time.sleep(0.6)

    print("=" * 52)
    print("  启程 · 学业规划助手（本地体验版）")
    print("  地址：%s" % url)
    print("  模型：%s" % ("已接入 " + cfg["llm"]["model"] if llm_ready(cfg) else "未配置 → 模拟模式"))
    st = bridge_status(cfg)
    print("  RAG ：%s" % (("桥接" + st + " " + cfg["rag"]["url"]) if st else "未配置 → 模拟检索"))
    if st in ("未启动", "加载中（稍等 20—80 秒）"):
        print("        提示：双击 start_all.bat 可一并拉起知识库桥接")
    print("  关闭窗口或按 Ctrl+C 结束")
    print("=" * 52)
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
