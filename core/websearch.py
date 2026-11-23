# -*- coding: utf-8 -*-
"""联网检索适配器（lan-share 票07）：Tavily 只读适配。

联网范围与次数全部在编排层控制（server.py prepare 在 E-05 none / V-03
blocked 时才调用），不作为模型的自由工具——触发条件是机器可判定的缺口，
不给模型「觉得资料不准就绕过」的自由裁量（2026-11-23 拍板，见 07 票）。

失败/超时返回空列表，由调用方按原「无资料」路径显式降级（W-02）——
联网是补充层，绝不阻塞主链路。纯标准库。
"""
import json
import time
import urllib.parse
import urllib.request

import qclog

LOG = qclog.get("app")

# 默认官方域后缀：命中即标「网络来源（官方）」，提示词里官方优先采信
DEFAULT_OFFICIAL = ("gov.cn", "bjeea.cn", "moe.gov.cn", "edu.cn")


def web_cfg(cfg):
    return (cfg or {}).get("web_search") or {}


def enabled(cfg):
    return bool(web_cfg(cfg).get("enabled")) and bool(str(web_cfg(cfg).get("api_key") or "").strip())


def _official(domain, domains):
    d = str(domain or "").lower()
    return any(d == o or d.endswith("." + o) or d.endswith(o) for o in domains or [])


def search(question, cfg, rid="-"):
    """Tavily 检索一次，返回 [{title,url,content,domain,official}]；失败返回 []。

    只取 max_results 条、content 原样（Tavily 已做正文抽取），域名按官方
    白名单打标。问题原样作为查询词——编排层已保证只在「本地没有」时才来。
    """
    w = web_cfg(cfg)
    if not enabled(cfg):
        return []
    q = str(question or "").strip()
    if not q:
        return []
    body = {
        "query": q[:400],
        "search_depth": "basic",
        "max_results": max(1, int(w.get("max_results") or 4)),
        "include_answer": False,
    }
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + str(w.get("api_key")).strip()},
        method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.time()
    try:
        with opener.open(req, timeout=int(w.get("timeout") or 15)) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as exc:
        LOG.warning("[%s] W-02 联网检索失败（%.1fs）：%s: %s", rid, time.time() - t0,
                    type(exc).__name__, str(exc)[:120])
        return []
    domains = w.get("official_domains") or list(DEFAULT_OFFICIAL)
    out = []
    for res in (data.get("results") or []):
        url = str(res.get("url") or "")
        if not url.startswith("http"):
            continue
        domain = (urllib.parse.urlparse(url).netloc or "").lower()
        out.append({
            "title": str(res.get("title") or url)[:120],
            "url": url,
            "content": str(res.get("content") or "").strip(),
            "domain": domain,
            "official": _official(domain, domains),
        })
    LOG.info("[%s] W-01 联网检索 | %d 条（官方 %d）| %.1fs", rid, len(out),
             sum(1 for x in out if x["official"]), time.time() - t0)
    return out
