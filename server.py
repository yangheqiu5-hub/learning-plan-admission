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
import sys
import time
import threading
import urllib.error
import urllib.request
import webbrowser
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


def child_brief(child):
    if not child:
        return "未填写档案"
    parts = []
    if child.get("grade"):
        parts.append(child["grade"])
    loc = loc_of(child)
    if loc:
        parts.append(loc)
    if child.get("name"):
        parts.insert(0, child["name"])
    return "｜".join(parts) if parts else "档案待完善"


# ---------------------------------------------------------------- 模型调用
LLM_STATE = {"main_fail": 0, "cooldown_until": 0.0, "last_used": "main"}
LLM_COOLDOWN = 300
LLM_FAIL_THRESHOLD = 2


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
    return bool(llm_candidates(cfg))


def _label(name):
    return "主模型" if name == "main" else "备用模型"


def _mark_ok(name, model):
    if name == "main":
        LLM_STATE["main_fail"] = 0
    if LLM_STATE.get("last_used") != name:
        LLM_STATE["last_used"] = name
        LOG.info("[llm] 当前使用%s：%s", _label(name), model)


def _mark_fail(name, exc):
    LOG.warning("[llm] %s失败：%s", _label(name), exc)
    if name != "main":
        return
    LLM_STATE["main_fail"] = LLM_STATE.get("main_fail", 0) + 1
    if LLM_STATE["main_fail"] >= LLM_FAIL_THRESHOLD:
        LLM_STATE["cooldown_until"] = time.time() + LLM_COOLDOWN
        LOG.warning("[llm] 主模型连续失败 %d 次，熔断 %d 秒，期间优先使用备用模型",
                    LLM_STATE["main_fail"], LLM_COOLDOWN)


def _post_chat(llm, messages, stream=False, max_tokens=None, temperature=None, timeout=None):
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
    """真正读一次流；首字超时抛 TimeoutError。

    计时必须从请求发出前开始：模型可能把几十秒全耗在建连和排队上，
    响应头回来后才开始吐字，若从 resp 拿到后才计时，超时永远不会触发。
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
                delta = obj.get("choices", [{}])[0].get("delta", {})
                piece = delta.get("content") or ""
            except Exception:
                continue
            if piece:
                got = True
                yield piece
    finally:
        resp.close()


def llm_stream_iter(cfg, messages, first_token_timeout=90):
    """主 → 备依次尝试；只有「还没吐出任何字」时失败才允许切换，避免半截拼接。"""
    cands = llm_candidates(cfg)
    if not cands:
        raise RuntimeError("没有可用的模型配置（检查 llm.api_key 与 llm.fallback.api_key）")
    last = None
    produced = 0
    for name, llm in cands:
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
    raise last or RuntimeError("所有模型均不可用")


def _complete_with(llm, messages, max_tokens=1200, temperature=0.3, timeout=None):
    resp = _post_chat(llm, messages, stream=False, max_tokens=max_tokens,
                      temperature=temperature, timeout=timeout or llm.get("timeout"))
    try:
        obj = json.loads(resp.read().decode("utf-8", "ignore"))
        return obj.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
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


def route_agent(question, cfg):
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
            out = llm_complete(
                cfg,
                [
                    {
                        "role": "system",
                        "content": "你是意图分类器。只输出 JSON，不要解释。可选值见列表，无法归类输出 general。",
                    },
                    {
                        "role": "user",
                        "content": "可选领域：\n%s\n\n用户问题：%s\n\n输出格式：{\"agent\":\"learning\"}" % (catalog, question),
                    },
                ],
                max_tokens=40,
                temperature=0,
                timeout=5,
            )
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


def detect_intent(question, cfg):
    """按「求证→对比→依据→概念→兜底方案」的顺序找第一个命中的类型。

    纯词根判定，零延迟。默认类型（方案类）不参与命中，作为兜底。
    两处兜底：①句尾是非问（…吗/么）归 L1，救回「X推荐吗」「能上吗」这类词表外问法；
    ②L4 按命中词分定义型/资源推荐型两套骨架。
    """
    ic = cfg.get("intent") or {}
    if not ic.get("enabled"):
        return None, "未启用"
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
            return pick_variant(t, hit), "命中「%s」" % hit
    if re.search(r"[吗么]\s*[？?!！]?\s*$", question):
        l1 = types.get("L1")
        if l1:
            return l1, "词根未命中，句尾是非问（…吗）→ 归入检核/求证"
    d = types.get(default_id)
    return d, "未命中求证/对比/依据/概念类词根 → 归入方案类"


def intent_block(intent):
    """把类型骨架拼成提示词片段：简单版规则 + 特别规范 + 详细版章节（末尾固定两章）。"""
    if not intent:
        return ""
    secs = intent.get("sections") or []
    lines = ["## %s、%s" % (CN_NUM[i] if i < len(CN_NUM) else str(i + 1), nm) for i, nm in enumerate(secs)]
    if intent.get("action"):
        lines.append("## 先做一件事")
    lines.append("## 给您的提醒")
    lines.append("## 下一步可以问")
    rule_txt = ""
    rules = intent.get("rules") or []
    if rules:
        rule_txt = "本题类型特别规范（与统一要求同等效力）：\n" + "".join("- %s\n" % r for r in rules)
    return (
        "\n【本题类型】%s（%s）\n"
        "%s\n"
        "%s\n"
        "骨架固定：按下面顺序写，标题文字可按内容微调，但不得增删章节、不得改顺序。\n"
        "%s\n"
        "「下一步可以问」只写 1—2 个有判断价值的反问（家长回答后能把方案收得更具体的），禁止写「还有什么想问的吗」。\n"
        "篇幅控制在 %d—%d 字，超了就删细节，不要靠注水凑字数。\n"
        % (intent.get("name"), intent.get("id"), intent.get("lead", ""),
           rule_txt, "\n".join(lines),
           intent.get("min_chars", 300), intent.get("max_chars", 900))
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
    lo, hi = intent.get("min_chars", 300), intent.get("max_chars", 900)
    ok = heads == expect and lo <= n <= hi
    LOG.info("[%s] G-12 后验 | 章节 %d/%d | 字数 %d（要求 %d—%d）| %s",
             rid, heads, expect, n, lo, hi, "达标" if ok else "未达标，仅记录")


# ---------------------------------------------------------------- 槽位判定
SYMPTOM_WORDS = ["粗心", "走神", "坐不住", "拖拉", "磨蹭", "慢", "做错", "不愿", "不想", "注意力", "记不住", "读不懂", "偏科", "厌学", "哭"]
DETAIL_WORDS = ["数学", "语文", "英语", "物理", "化学", "上课", "考试", "测验", "背诵", "阅读", "写字", "老师", "同学", "每天", "每周", "每次", "分钟", "小时", "一年级", "二年级", "三年级", "四年级", "五年级", "六年级", "初一", "初二", "初三", "高一", "高二", "高三", "成绩", "分数", "错题"]
DURATION_WORDS = ["两周", "一个月", "半年", "一年", "很久", "一直", "从小学", "开学", "最近", "上次"]
CITY_WORDS = ["北京", "上海", "天津", "重庆", "广州", "深圳", "杭州", "南京", "苏州", "成都", "武汉", "西安", "济南", "青岛", "郑州", "长沙", "合肥", "福州", "厦门", "宁波", "无锡", "石家庄", "太原", "沈阳", "大连", "长春", "哈尔滨", "南昌", "昆明", "贵阳", "南宁", "海口", "兰州", "银川", "西宁", "乌鲁木齐", "呼和浩特"]
# 以「区/县」结尾但不是行政区划的普通词：防止「学区房」「跨区转学」这类词被误抓成区县
DISTRICT_STOP = {"学区", "社区", "园区", "城区", "小区", "考区", "赛区", "辖区", "厂区", "景区",
                 "山区", "灾区", "营区", "防区", "跨区", "市区", "郊区", "本区", "外区", "分区"}


def find_district(text):
    """从问题里找区县名（带区/县后缀），过滤「学区」这类普通词。找不到返回 None。"""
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
    m = re.search(r"(小学)?([一二三四五六1-6])年级", text)
    if m:
        n = m.group(2)
        return "小学" + n + "年级" if n in "123456" else n + "年级"
    m = re.search(r"(初|高)([一二三1-3])", text)
    if m:
        return m.group(1) + "中" + m.group(2) + "年级"
    return None


def slot_from_question(slot, question, child):
    """只从当前这句话里抽取，返回 (值, 来源)。来源：input / profile"""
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


def slot_value(slot, question, child):
    """先看这句话，再取档案里记录过的答案——记录过的就不再追问。"""
    val, src = slot_from_question(slot, question, child)
    if val:
        return val, src
    lv = ((child.get("learned") or {}).get(slot["key"]) or {}).get("v")
    if lv:
        return lv, "learned"
    return None, None


def judge_slots(agent, question, child, cfg=None):
    """槽位判定。返回 (slots, missing, trace, patch)。

    patch 是本轮新得知、需要写回档案的项：问题里提到的 + 家长在表单里填的。
    已经记录过的槽位不再追问，直接当作已知信息。
    cfg 里的 routing.universal_slots（如年级）是跨专家通用槽位，追加到专家槽位之后，
    key 重复时专家槽位优先。
    """
    slots, missing, trace, patch = {}, [], [], []
    agent_slots = agent.get("slots") or []
    seen = {s["key"] for s in agent_slots}
    universal = [u for u in ((cfg or {}).get("routing") or {}).get("universal_slots", [])
                 if u.get("key") not in seen]
    for s in list(agent_slots) + universal:
        val, src = slot_value(s, question, child)
        if val:
            if src == "learned":
                slots[s["key"]] = val + "（档案已记录）"
                trace.append({"code": "S-02", "text": "槽位「%s」已记录在档案，不再追问" % s["label"]})
            elif src == "profile":
                slots[s["key"]] = val
                trace.append({"code": "S-02", "text": "槽位「%s」取自档案（%s）" % (s["label"], "按区县执行" if s["key"] == "district" else "无需追问")})
            else:
                slots[s["key"]] = val
                patch.append({"key": s["key"], "label": s["label"],
                              "value": val if len(val) <= 60 else val[:60] + "…",
                              "from": "问题中提到"})
                trace.append({"code": "S-02", "text": "槽位「%s」已取得（用户输入）并记入档案" % s["label"]})
        elif s.get("required"):
            missing.append(s)
            trace.append({"code": "S-02", "text": "槽位「%s」档案无记录 → 下发澄清表单" % s["label"]})
        else:
            trace.append({"code": "S-02", "text": "槽位「%s」缺失但非必需，不打断作答" % s["label"]})
    return slots, missing, trace, patch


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
    """从问题里认出年级、区县，与档案不一致就写回去（家长本人说的，以本次为准）。"""
    out = []
    g = guess_grade(question)
    if g and g != (child.get("grade") or ""):
        out.append({"key": "grade", "label": "就读年级", "value": g,
                    "old": child.get("grade") or "", "from": "问题中提到"})
    d = find_district(question)
    if d:
        d = clean_district(d)
        if d and d != (child.get("district") or ""):
            out.append({"key": "district", "label": "区 / 县", "value": d,
                        "old": child.get("district") or "", "from": "问题中提到"})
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


def build_messages(question, agent, child, slots, evidence, gate, kind, intent=None):
    slot_lines = "\n".join("- %s：%s" % (k, v) for k, v in slots.items()) or "- 无额外补充信息"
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

    system = """你在给家长写一份拿走就能执行的方案，不是写科普文章，也不是聊天。
你是「{name}」，负责{persona}。服务对象是中小学生家长。

【统一要求】
1. 结论前置：第一句话就是答案。不要复述问题，不要用「这个问题问得好」「我们来分析一下」「希望对您有帮助」「综上所述」这类过渡句，一句都不要。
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
{intent_block}{gate_rule}{medical_rule}
【孩子档案】
{brief}

【本次已知信息】
{slots}

【参考资料】
{evidence}
""".format(
        name=agent["name"],
        persona=agent["persona"],
        intent_block=intent_block(intent),
        gate_rule=gate_rule,
        medical_rule=medical_rule,
        brief=json.dumps({k: v for k, v in child.items() if k not in ("id", "scores")}, ensure_ascii=False),
        slots=slot_lines,
        evidence=ev_block,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]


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
    brief = {k: v for k, v in child.items() if k not in ("id", "scores")}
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
            if not child:
                LOG.warning("[%s] 拦截：未建立孩子档案", rid)
                return self._json({"error": "no_child", "message": "请先在「档案」中建立孩子信息，再来咨询。"}, 400)
            LOG.info("[%s] 档案：%s | 区县级=%s | 成绩=%s",
                     rid, child_brief(child), loc_of(child) or "缺失",
                     ",".join("%s=%s" % (k, v) for k, v in (child.get("scores") or {}).items() if v) or "未填")

            t = time.time()
            agent, how, why = route_agent(question, cfg)
            trace = [{"code": "R-01", "text": "路由「%s」→ %s（%s）" % (agent["name"], how, why)}]
            LOG.info("[%s] R-01 路由 → %s | 方式=%s | %s | %.2fs", rid, agent["name"], how, why, time.time() - t)

            intent, intent_why = detect_intent(question, cfg)
            trace.append({"code": "T-00", "text": "问题类型：%s（%s）" % (
                intent["name"] if intent else "未启用", intent_why)})
            LOG.info("[%s] T-00 类型 | %s | %s", rid, (intent or {}).get("name", "未启用"), intent_why)

            t = time.time()
            slots, missing, slot_trace, patch = judge_slots(agent, question, child, cfg)
            trace.extend(slot_trace)
            for u in detect_updates(question, child):
                patch.append(u)
                trace.append({"code": "S-04", "text": "档案更新：%s %s → %s（%s）" % (
                    u["label"], ("「" + u["old"] + "」") if u["old"] else "空", u["value"], u["from"])})
                LOG.info("[%s] S-04 档案更新 %s：%s -> %s", rid, u["key"], u["old"] or "空", u["value"])
            LOG.info("[%s] S-02 槽位 | 取得 %d 项：%s | 缺失 %d 项：%s | %.2fs",
                     rid, len(slots), json.dumps(slots, ensure_ascii=False) if slots else "-",
                     len(missing), ",".join(s["key"] for s in missing) or "-", time.time() - t)

            extra = data.get("extra_slots") or {}
            if extra:
                label_of = {x["key"]: x["label"] for x in (agent.get("slots") or [])}
                filled = 0
                for k, v in extra.items():
                    if v:
                        slots[k] = v
                        patch.append({"key": k, "label": label_of.get(k, k), "value": v, "from": "家长补充"})
                        filled += 1
                missing = [s for s in missing if not extra.get(s["key"])]
                trace.append({"code": "S-03", "text": "家长补充 %d 项信息 → 按补充值重新作答" % filled})
                LOG.info("[%s] S-03 家长补充 %d 项：%s", rid, filled, json.dumps(extra, ensure_ascii=False))

            t = time.time()
            evidence, ev_src = rag_search(question, cfg, rid)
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
            if missing:
                form = {
                    "title": "补充关键信息（可跳过）",
                    "hint": "这几项会直接改变结论，补充后回答会更准；不填也能拿到通用答案。",
                    "fields": [
                        {"key": s["key"], "label": s["label"], "type": s.get("type", "select"),
                         "options": s.get("options") or [], "placeholder": s.get("placeholder") or ""}
                        for s in missing
                    ],
                }

            if patch:
                LOG.info("[%s] S-05 写入档案 %d 项：%s", rid, len(patch),
                         json.dumps([(p0["key"], p0["value"]) for p0 in patch], ensure_ascii=False))
            LOG.info("[%s] P-05 澄清表单=%s | 准备完成 %.2fs",
                     rid, ("下发表单 %d 项" % len(missing)) if missing else "不追问",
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
                "profile_patch": patch,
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
            intent, intent_why = detect_intent(question, cfg)
            LOG.info("[%s] T-00 类型（生成侧）| %s | %s", rid,
                     (intent or {}).get("name", "未启用"), intent_why)
            if llm_ready(cfg):
                messages = build_messages(question, agent, child, slots, evidence, gate, kind, intent)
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


def main():
    ensure_config()
    cfg = load_config()
    port = int(cfg.get("app", {}).get("port", 8777))
    if len(sys.argv) > 1 and sys.argv[1].isdigit():
        port = int(sys.argv[1])
    url = "http://127.0.0.1:%d/" % port
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        print("端口 %d 已被占用——服务应该已经在运行了。" % port)
        print("直接打开：%s" % url)
        webbrowser.open(url)
        time.sleep(2)
        return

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
