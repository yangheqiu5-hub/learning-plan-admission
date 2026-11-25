# -*- coding: utf-8 -*-
"""联网检索适配器（lan-share 票07）：Tavily 只读适配。

联网范围与次数全部在编排层控制（server.py prepare 在 E-05 none / V-03
blocked 时才调用），不作为模型的自由工具——触发条件是机器可判定的缺口，
不给模型「觉得资料不准就绕过」的自由裁量（2026-11-23 拍板，见 07 票）。

来源分三档（2026-11-24 修订）：official（官方）/ unofficial（已知非官方
平台）/ unknown（未标注）。判定只做域名规则的「相等或真子域」匹配，不做
证书、备案、页面自证——它是提示词采信口径的依据，不是安全边界。

失败/超时返回空列表，由调用方按原「无资料」路径显式降级（W-02）——
联网是补充层，绝不阻塞主链路。纯标准库。
"""
import json
import time
import urllib.parse
import urllib.request

import qclog

LOG = qclog.get("app")

# 默认官方域：命中即标「网络来源（官方）」，提示词里官方优先采信。
# 规则语义统一为「相等或子域」——gov.cn 覆盖 *.gov.cn，不需要写星号。
DEFAULT_OFFICIAL = ("gov.cn", "bjeea.cn", "moe.gov.cn", "edu.cn")

# 已知非官方平台：内容平台/UGC 只作线索，不当政策依据或数字出处。
# 不列培训机构——它们可能是合法信息源，只是不该给政策背书，归 unknown。
DEFAULT_UNOFFICIAL = ("zhihu.com", "baike.baidu.com", "baijiahao.baidu.com",
                      "sohu.com", "163.com", "sina.com.cn", "weibo.com",
                      "xiaohongshu.com", "douyin.com", "bilibili.com",
                      "toutiao.com")

# 单条联网正文上限：本地证据有 clip_sentence(1200)，联网结果没理由更长；
# 不裁的话 max_results 条 × 每条约 2k 字符会直接把提示词撑大。
_CONTENT_CLIP = 1200


def web_cfg(cfg):
    """取 web_search 段；热改配置手滑写成字符串/列表时回落空表。

    config.json 每次 POST 热加载且无 schema 校验，一段写错不该让整个
    /api/prepare 500——回落空表等于「联网关闭」，主链路照常。
    """
    w = (cfg or {}).get("web_search")
    return w if isinstance(w, dict) else {}


def enabled(cfg):
    return bool(web_cfg(cfg).get("enabled")) and bool(str(web_cfg(cfg).get("api_key") or "").strip())


def _rules(w, key, default):
    """规则表：键缺失才用默认；显式写 [] 表示「没有这条规则」，不再回落默认。"""
    raw = (w or {}).get(key)
    if raw is None:
        return list(default)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return list(default)
    out = []
    for x in raw:
        r = _norm_rule(x)
        if r:
            out.append(r)
    return out


def _int(w, key, default):
    try:
        return int((w or {}).get(key))
    except (TypeError, ValueError):
        return default


def _host(url):
    """URL → 主机名：urlparse 的 hostname 自动去端口/userinfo，且已小写。"""
    try:
        return (urllib.parse.urlparse(url or "").hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _norm_rule(rule):
    """规则归一化：`https://www.x.cn`、`*.x.cn`、`x.cn.` 统一成主机名。

    配置里常见两种手滑写法：从地址栏复制的完整 URL、带星号的通配写法。
    不归一化时前者会让官方判定静默降级、include_domains 带着整条 URL 外发。
    """
    s = str(rule or "").strip().lower()
    if "://" in s:
        s = _host(s)
    if s.startswith("*."):
        s = s[2:]
    return s.rstrip(".")


def _clean_url(url):
    """只放行干净的 http/https URL；不合格返回空串。

    联网结果是外部不可信数据：前端会把它拼进 href，含引号就能逃出属性；
    含空白/控制字符还会污染日志。这里在入口剔除，前端 esc 是第二道保险。
    """
    s = str(url or "").strip()
    if not s or any(c in s for c in '"\'<>') or any(c.isspace() or ord(c) < 32 for c in s):
        return ""
    try:
        u = urllib.parse.urlparse(s)
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not u.hostname:
        return ""
    return s


def _match(host, rule):
    """相等或真子域。规则里的 `*.` 只是可读写法，语义与裸域名一致。"""
    host = str(host or "").strip().lower().rstrip(".")
    r = _norm_rule(rule)
    if not r or not host:
        return False
    return host == r or host.endswith("." + r)


def _tier(host, official, unofficial):
    """三档来源判定：官方优先，其次已知非官方平台，其余未标注。"""
    if any(_match(host, r) for r in official or []):
        return "official"
    if any(_match(host, r) for r in unofficial or []):
        return "unofficial"
    return "unknown"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝一切重定向：API 调用不需要跳转，而 urllib 转发时只过滤
    content-length/content-type，Authorization 头会原样跟着走——被 302
    到别的域就等于把 api_key 发出去。返回 None 让上层抛 HTTPError，
    照常落进 _fetch 的 except（W-02/W-03），不静默。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(q, w, rid, include_domains, timeout):
    """发一次 Tavily 请求；返回原始 results 列表，失败/格式异常返回 None。

    非 dict 响应（网关改版、错误页返回列表）当作失败处理，不能让它冒到
    prepare 层变成 500。失败日志只在最终一段记 W-02，避免两段检索时翻倍。
    """
    body = {
        "query": q[:400],
        "search_depth": "basic",
        "max_results": max(1, _int(w, "max_results", 4)),
        "include_answer": False,
    }
    if include_domains:
        body["include_domains"] = list(include_domains)  # 调用方已归一化
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + str(w.get("api_key")).strip()},
        method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as exc:
        if include_domains:
            # 官方域优先只是加分项，失败就静默回落全网，不单独记 W-02
            LOG.info("[%s] W-03 官方域优先检索失败（%.1fs），回落全网：%s: %s",
                     rid, time.time() - t0, type(exc).__name__, str(exc)[:120])
        else:
            LOG.warning("[%s] W-02 联网检索失败（%.1fs）：%s: %s", rid, time.time() - t0,
                        type(exc).__name__, str(exc)[:120])
        return None
    if not isinstance(data, dict):
        if not include_domains:
            LOG.warning("[%s] W-02 联网检索响应格式异常（%s）", rid, type(data).__name__)
        return None
    return data.get("results") or []


def search(question, cfg, rid="-"):
    """Tavily 检索，返回 [{title,url,content,domain,tier,official}]；失败返回 []。

    只取 max_results 条、content 原样（Tavily 已做正文抽取），域名按规则表
    打三档标签。问题原样作为查询词——编排层已保证只在「本地没有」时才来。

    official_first 打开时先限定官方域搜一次（超时压到 6 秒），空手再放开
    全网——把「官方优先」从提示词层前移到检索层，代价是最坏多等一段。
    """
    w = web_cfg(cfg)
    if not enabled(cfg):
        return []
    q = str(question or "").strip()
    if not q:
        return []
    official = _rules(w, "official_domains", DEFAULT_OFFICIAL)
    unofficial = _rules(w, "content_farm_domains", DEFAULT_UNOFFICIAL)
    timeout = max(1, _int(w, "timeout", 10))
    limit = max(1, _int(w, "max_results", 4))
    t_all = time.time()

    results = None
    if w.get("official_first") and official:
        results = _fetch(q, w, rid, official, min(timeout, 6))
        if results:
            LOG.info("[%s] W-03 官方域优先命中 %d 条", rid, len(results))
    if not results:
        results = _fetch(q, w, rid, None, timeout)
    if results is None:
        return []

    out, seen = [], set()
    for res in results:
        if len(out) >= limit:
            break
        if not isinstance(res, dict):
            continue
        url = _clean_url(res.get("url"))
        if not url or url in seen:
            continue
        content = str(res.get("content") or "").strip()
        if not content:
            # 空正文宁可不放：进证据列表就是「看着有依据、实际什么都没有」
            continue
        seen.add(url)
        domain = _host(url)
        tier = _tier(domain, official, unofficial)
        out.append({
            "title": str(res.get("title") or url)[:120],
            "url": url,
            "content": content[:_CONTENT_CLIP],
            "domain": domain,
            "tier": tier,
            "official": tier == "official",
        })
    counts = {t: sum(1 for x in out if x["tier"] == t)
              for t in ("official", "unofficial", "unknown")}
    if out:
        LOG.info("[%s] W-01 联网检索 | %d 条（官方 %d / 非官方 %d / 未标注 %d）| %.1fs",
                 rid, len(out), counts["official"], counts["unofficial"],
                 counts["unknown"], time.time() - t_all)
    else:
        # 空手只留普通日志，W-02 由 server 统一记，避免同一事件两个码
        LOG.info("[%s] 联网检索空手（响应 %d 条，过滤后 0 条）| %.1fs",
                 rid, len(results), time.time() - t_all)
    return out
