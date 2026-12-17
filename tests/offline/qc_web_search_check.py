"""联网主题逐条过滤 + 官方域收窄的离线验收（ADR-0091/0089/0090）。

为什么单独测：河北赋分四问的失败形态是「结果非空、但条条不对题」——招生
章程 PDF、考试院招标公告、军士/考研公示、外省院校转载页都以 official 进了
证据。这类错误的共性是「域名对、主题错」，所以验收必须把「官方域返回什么」
和「全网返回什么」写死，逐条钉住过滤与分档——离线跑，不联网、不需要 key。

monkeypatch 只替网络出口（_fetch / _post_json），search/_tier/_topic_hit 全走真代码。
"""

import copy
import io
import os
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from core import websearch as _ws  # noqa: E402

FAIL = []
_ORIG_FETCH = _ws._fetch
_ORIG_POST = _ws._post_json

# 故意带 edu.cn：运行时 config.json 仍列着它，W-09 必须无条件忽略。
# topic_grade 显式 False：ADR-0090 后语义判定默认开，基础用例固定走字符串回退口径，
# 语义判定路径由 grade_cases() 单独打桩验收。
CFG = {"web_search": {"enabled": True, "api_key": "test", "official_first": True,
                      "max_results": 4, "timeout": 10, "topic_grade": False,
                      "official_domains": ["gov.cn", "bjeea.cn", "moe.gov.cn", "edu.cn"]}}


def check(title, ok, detail=""):
    print(("  ✅ " if ok else "  ❌ ") + title + ("" if ok else "：" + str(detail)[:200]))
    if not ok:
        FAIL.append(title)


def item(url, title, content="正文"):
    return {"url": url, "title": title, "content": content}


def run(query, pdom_items=None, official_items=None, net_items=None, provinces=None):
    """跑一次 search()，三路桩：省域 / 通用官方域 / 全网（None = 该路空手）。"""
    calls = []

    def fake(q, w, rid, include_domains, timeout):
        got = list(include_domains) if include_domains else None
        calls.append(got)
        if got is None:
            return net_items
        want = _ws.official_domains_for(_ws._provinces_in(q) or list(provinces or []))
        if want and got == want:
            return pdom_items
        return official_items

    _ws._fetch = fake
    try:
        out = _ws.search(query, CFG, "qc", provinces)
    finally:
        _ws._fetch = _ORIG_FETCH
    return out, calls


def titles(out):
    return " / ".join(x["title"] for x in out)


def run_http(query, tavily=None, bocha=None, provinces=None, cfg_extra=None,
             tavily_down=False):
    """走真 search()，只替掉 HTTP 出口：能看到下发的参数与外发域名。"""
    posts = []

    def fake_post(url, body, headers, timeout):
        posts.append((url, body))
        if "tavily" in url:
            if tavily_down:
                raise OSError("stub: tavily down")
            return {"results": tavily or []}
        return {"data": {"webPages": {"value": bocha or []}}}

    cfg = copy.deepcopy(CFG)
    cfg["web_search"].update(cfg_extra or {})
    _ws._post_json = fake_post
    try:
        out = _ws.search(query, cfg, "qc", provinces)
    finally:
        _ws._post_json = _ORIG_POST
    return out, posts


def engine_cases():
    print("")
    print("引擎参数与第二路（ADR-0089）")
    print("")

    _gold = item("https://www.hebeea.edu.cn/a.html", "河北省高考赋分办法", "赋分 折算")
    _gold["published_date"] = "2026-03-01"
    _out, _posts = run_http("河北 赋分政策", tavily=[_gold])
    _body = _posts[0][1]
    check("Tavily 参数：默认 basic（advanced 烧套餐，实测 432 全灭）",
          _body.get("search_depth") == "basic", _body)
    _out, _posts = run_http("河北 赋分政策", tavily=[_gold],
                            cfg_extra={"search_depth": "advanced"})
    check("Tavily 参数：显式配置才上 advanced",
          _posts[0][1].get("search_depth") == "advanced", _posts[0][1])
    check("Tavily 参数：要发布日期", _body.get("include_published_date") is True, _body)
    check("Tavily 参数：默认不做时效硬过滤（政策原文常无日期）",
          "filter_by_published_date" not in _body and "time_range" not in _body, _body)
    check("发布日期透传进结果", _out and _out[0]["published"] == "2026-03-01", _out)

    _out, _posts = run_http("河北 赋分政策", tavily=[_gold],
                            cfg_extra={"time_range": "year", "filter_by_published_date": True})
    _body = _posts[0][1]
    check("时效过滤：显式配置才下发",
          _body.get("time_range") == "year" and _body.get("filter_by_published_date") is True,
          _body)

    # 排序：official 永远在前；同档内新者优先。
    _old = item("https://www.hebeea.edu.cn/old.html", "2019年赋分办法", "赋分")
    _old["published_date"] = "2019-05-01"
    _new = item("https://www.hebeea.edu.cn/new.html", "2026年赋分问答", "赋分")
    _new["published_date"] = "2026-01-05"
    _pad = item("https://www.fdzcxy.edu.cn/p.html", "赋分政策解读", "赋分")
    _pad["published_date"] = "2026-06-01"
    _out, _ = run_http("河北 赋分政策", tavily=[_old, _pad, _new])
    check("排序：official 在前，同档新者优先",
          [x["title"] for x in _out][:2] == ["2026年赋分问答", "2019年赋分办法"],
          titles(_out))

    # 第二路：Tavily 挂掉时博查顶上，导航页按 isNavigational 直接丢。
    _bocha = [
        {"url": "https://www.hebeea.edu.cn/fd.html", "name": "河北省赋分办法问答",
         "summary": "赋分 等级赋分", "datePublished": "2026-04-02", "isNavigational": False},
        {"url": "https://www.hebeea.edu.cn/nav.html", "name": "普通高考--河北省教育考试院",
         "summary": "栏目首页", "datePublished": "", "isNavigational": True},
    ]
    _out, _posts = run_http("河北 赋分政策", bocha=_bocha, tavily_down=True,
                            cfg_extra={"bocha_api_key": "stub"})
    check("博查兜底：Tavily 失败时顶上", len(_out) == 1 and "赋分办法问答" in _out[0]["title"],
          titles(_out))
    check("博查兜底：isNavigational 导航页丢弃", all("nav" not in x["url"] for x in _out),
          [x["url"] for x in _out])
    check("博查兜底：datePublished 透传", _out and _out[0]["published"] == "2026-04-02", _out)
    _bocha_body = [b for u, b in _posts if "bocha" in u]
    check("博查兜底：域限定走 include（子域可控）",
          _bocha_body and _bocha_body[0].get("include") == "hebeea.edu.cn", _bocha_body)

    _out, _posts = run_http("河北 赋分政策", bocha=_bocha, tavily_down=True)
    check("博查兜底：未配 key 时保持空手，不外发",
          _out == [] and not any("bocha" in u for u, _ in _posts),
          [u for u, _ in _posts])

    # Tavily 的 published_date 是 RFC-822：直接拿去排序等于按星期几排。
    _rfc = item("https://www.hebeea.edu.cn/r.html", "河北省赋分办法（RFC 日期）", "赋分")
    _rfc["published_date"] = "Fri, 09 May 2025 00:00:00 GMT"
    _out, _ = run_http("河北 赋分政策", tavily=[_rfc])
    check("日期归一：RFC-822 → YYYY-MM-DD",
          bool(_out) and _out[0]["published"] == "2025-05-09", _out)

    # 套餐不支持 advanced：Tavily 回 HTTP 432（实测 20/35 查询空手的原因）。
    _depths = []

    def fake_post(url, body, headers, timeout):
        _depths.append(body.get("search_depth"))
        if body.get("search_depth") == "advanced":
            raise urllib.error.HTTPError(url, 432, "quota", None, None)
        return {"results": [_gold]}

    _grade_cfg = copy.deepcopy(CFG)
    _grade_cfg["web_search"]["search_depth"] = "advanced"
    _ws._post_json = fake_post
    _ws._DEPTH["degraded"] = False
    try:
        _out = _ws.search("河北 赋分政策", _grade_cfg, "qc")
    finally:
        _ws._post_json = _ORIG_POST
        _ws._DEPTH["degraded"] = False
    check("advanced 被拒（432）：当场退回 basic 并拿到结果",
          bool(_out) and _depths[:2] == ["advanced", "basic"], _depths[:4])


def grade_cases():
    print("")
    print("主题语义判定（topic_grade 默认开，ADR-0090）")
    print("")

    _noise = item("https://www.hebeea.edu.cn/js.html", "2026年定向培养军士须知", "高考 招生")
    _gold = item("https://www.hebeea.edu.cn/fd.html", "河北省高考赋分办法", "赋分")
    _orig_grade = _ws._grade_by_llm
    try:
        _ws._grade_by_llm = lambda items, q, cfg, rid: {0}
        _out, _ = run_http("河北 赋分政策", tavily=[_noise, _gold],
                           cfg_extra={"topic_grade": True})
        check("语义判定：按模型给的下标保留（字符串门槛让位）",
              len(_out) == 1 and "军士" in _out[0]["title"], titles(_out))

        _ws._grade_by_llm = lambda items, q, cfg, rid: None
        _out, _ = run_http("河北 赋分政策", tavily=[_noise, _gold],
                           cfg_extra={"topic_grade": True})
        check("语义判定不可用：official 降级 unknown 保留，不退回词表（ADR-0090）",
              len(_out) == 2 and all(x["tier"] == "unknown" and not x["official"] for x in _out),
              [(x["title"], x["tier"]) for x in _out])

        _ws._grade_by_llm = lambda items, q, cfg, rid: None
        _out, _ = run_http("河北 赋分政策", tavily=[_noise, _gold])
        check("显式关闭 topic_grade：不调模型也不扩候选池", len(_out) == 1, titles(_out))
    finally:
        _ws._grade_by_llm = _orig_grade

    print("")
    print("语义主判定：词表外问法 + 三态（ADR-0090）")
    print("")

    # 词表外问法（2026-12-17 核实 _topic_terms 为空）：字符串门槛整条失效的场景，
    # 现在由模型判定接管。
    check("词表外问法：_topic_terms 为空（「河北 科目怎么搭配」）",
          _ws._topic_terms("河北 科目怎么搭配") == [])
    check("词表外问法：_topic_terms 为空（「河北 高中学业水平考试怎么算」）",
          _ws._topic_terms("河北 高中学业水平考试怎么算") == [])

    import core.llm as _llm_mod
    _orig_complete = _llm_mod.llm_complete
    _mix = [
        item("https://www.hebeea.edu.cn/zb.html", "河北省教育考试院招标公告", "评卷 招标"),
        item("https://www.hebeea.edu.cn/dp.html", "河北省高考选考科目搭配建议", "选科 搭配"),
    ]
    try:
        # a. 词表外问法 + 模型逐条判：只留对题条目，招标公告丢弃。
        _llm_mod.llm_complete = lambda cfg, msgs, **kw: (
            '[{"i":1,"topic_ok":false,"province_ok":true,"reason":"招标公告"},'
            '{"i":2,"topic_ok":true,"province_ok":true,"reason":"选科搭配"}]')
        _out, _ = run_http("河北 科目怎么搭配", tavily=list(_mix),
                           cfg_extra={"topic_grade": True})
        check("a. 词表外问法：模型逐条判生效（招标丢、对题留且 official）",
              len(_out) == 1 and "搭配" in _out[0]["title"] and _out[0]["tier"] == "official",
              [(x["title"], x["tier"]) for x in _out])

        # b. grade 关 + terms 为空：official 不放行，降级 unknown 保留进池。
        _out, _ = run_http("河北 科目怎么搭配", tavily=list(_mix))
        check("b. grade 关 + 词表 miss：official 降级 unknown、池不清空",
              len(_out) == 2 and all(x["tier"] == "unknown" and not x["official"]
                                     for x in _out),
              [(x["title"], x["tier"]) for x in _out])

        # c. 模型坏 JSON → official 降级 unknown，条目保留。
        _llm_mod.llm_complete = lambda cfg, msgs, **kw: "我无法判断这些结果"
        _out, _ = run_http("河北 科目怎么搭配", tavily=list(_mix),
                           cfg_extra={"topic_grade": True})
        check("c. 模型坏 JSON：official 降级 unknown、条目保留",
              len(_out) == 2 and all(x["tier"] == "unknown" for x in _out),
              [(x["title"], x["tier"]) for x in _out])

        # d. 模型抛异常 → 同 c。
        def _boom(cfg, msgs, **kw):
            raise RuntimeError("stub: llm down")
        _llm_mod.llm_complete = _boom
        _out, _ = run_http("河北 科目怎么搭配", tavily=list(_mix),
                           cfg_extra={"topic_grade": True})
        check("d. 模型抛异常：official 降级 unknown、条目保留",
              len(_out) == 2 and all(x["tier"] == "unknown" for x in _out),
              [(x["title"], x["tier"]) for x in _out])

        # e′. 模型合法空数组 = 判全部不相关：池清空、不回落词表（下游 W-02）。
        _llm_mod.llm_complete = lambda cfg, msgs, **kw: "[]"
        _out, _ = run_http("河北 科目怎么搭配", tavily=list(_mix),
                           cfg_extra={"topic_grade": True})
        check("e′. 模型判全部不相关（空数组）：结果为空且不回落词表",
              _out == [], titles(_out))

        # 解析健壮性：JSON 外面裹了解释文字也能抽出数组。
        _llm_mod.llm_complete = lambda cfg, msgs, **kw: (
            '好的，判定如下：[{"i":1,"topic_ok":false},{"i":2,"topic_ok":true}] 以上。')
        _out, _ = run_http("河北 科目怎么搭配", tavily=list(_mix),
                           cfg_extra={"topic_grade": True})
        check("容错：解释文字包裹 JSON 数组也能解析",
              len(_out) == 1 and "搭配" in _out[0]["title"], titles(_out))

        # province_ok=false 的条目同样丢弃。
        _llm_mod.llm_complete = lambda cfg, msgs, **kw: (
            '[{"i":1,"topic_ok":true,"province_ok":false,"reason":"讲山东省"},'
            '{"i":2,"topic_ok":true,"province_ok":true,"reason":"河北选科"}]')
        _out, _ = run_http("河北 科目怎么搭配", tavily=list(_mix),
                           cfg_extra={"topic_grade": True})
        check("属地判定：province_ok=false 的条目丢弃",
              len(_out) == 1 and "搭配" in _out[0]["title"], titles(_out))
    finally:
        _llm_mod.llm_complete = _orig_complete

    check("_topic_hit 空 terms 不再放行（fail-open 收口）",
          _ws._topic_hit({"title": "河北省高考报名", "content": "高考"}, []) is False)


def cases():
    print("")
    print("河北四问：招生章程 PDF 不能以 official 进证据")
    print("")

    # file.hebeea.edu.cn 的招生章程 PDF：域名是本省考试机构，主题是招生章程，
    # 与「等级赋分怎么算」无关；PDF 正文抽取乱序，正文里偶然出现「赋分」也不算。
    _pdf = item("https://file.hebeea.edu.cn/zszc2026.pdf", "河北农业大学2026年招生章程",
                "考生须知 …… 赋分 录取 规则（PDF 抽取乱序）")
    _out, _calls = run("河北 等级赋分怎么算", pdom_items=[_pdf], net_items=[_pdf])
    check("PDF 无主题词：省域+全网同 PDF → 空手", _out == [], titles(_out))
    check("PDF 无主题词：仍然搜过省域与全网", _calls[0] is not None and None in _calls, _calls)

    _pdf2 = item("https://file.hebeea.edu.cn/fd2026.pdf",
                 "河北省普通高中学业水平考试等级赋分办法", "……")
    _out, _ = run("河北 等级赋分怎么算", pdom_items=[_pdf2])
    check("PDF 标题命中主题：保留且为 official",
          len(_out) == 1 and _out[0]["official"] and _out[0]["tier"] == "official", titles(_out))

    print("")
    print("河北四问：招标/军士/考研公示不能占位")
    print("")

    _gold = item("https://www.hebeea.edu.cn/fd.html", "河北省技能大赛赋分办法问答",
                 "获奖等级对应赋分")
    _noise = [
        item("https://www.hebeea.edu.cn/zb.html", "河北省教育考试院招标公告",
             "评卷技术服务 招标"),
        item("https://www.hebeea.edu.cn/js.html", "2026年定向培养军士须知",
             "高考 招生 面试"),
        item("https://www.hebeea.edu.cn/ky.html", "2026年硕士研究生招生考试公告",
             "考研 招生 报名"),
    ]
    _net = [
        item("https://www.fdzcxy.edu.cn/a.html", "河北赋分政策解读", "赋分 等级赋分 折算"),
        item("https://www.fdzcxy.edu.cn/b.html", "河北赋分问答", "再选科目 赋分"),
        item("https://www.fdzcxy.edu.cn/c.html", "等级赋分怎么算", "赋分 公式"),
    ]
    _out, _ = run("河北 赋分政策", pdom_items=[_gold] + _noise, net_items=_net)
    _t = titles(_out)
    check("对题条目排首位", bool(_out) and "技能大赛" in _out[0]["title"], _t)
    check("招标/军士/考研公示不出现", not any(k in _t for k in ("招标", "军士", "考研")), _t)
    check("不足 max_results 用全网补位（4 条）", len(_out) == 4, _t)
    check("转载页仍为 unknown（edu.cn 不再整域官方）",
          all(x["tier"] == "unknown" for x in _out[1:]), titles(_out[1:]))

    print("")
    print("河北四问：省域超时回落的全网结果不得继承 official")
    print("")

    _foreign = [item("https://www.whxy.edu.cn/%d.html" % i, "河北高考赋分办法（转载）%d" % i,
                     "赋分 等级赋分 折算") for i in range(4)]
    _out, _ = run("河北 高考赋分办法", pdom_items=None, official_items=_foreign)
    check("超时回落：条数照旧 4 条", len(_out) == 4, len(_out))
    check("超时回落：无一条 official", all(x["tier"] == "unknown" for x in _out),
          [(x["domain"], x["tier"]) for x in _out])

    print("")
    print("河北四问：省域噪声占满也不保留")
    print("")

    _nz = [item("https://www.hebeea.edu.cn/n%d.html" % i, "河北省2026年高考报名须知%d" % i,
                "河北 高考 报名 流程") for i in range(4)]
    _nz_net = [item("https://www.fdzcxy.edu.cn/n%d.html" % i, "河北高考报名须知%d" % i,
                    "河北 高考 报名") for i in range(4)]
    _out, _ = run("河北 再选科目 等级赋分", pdom_items=_nz, net_items=_nz_net)
    check("噪声占满：宁空不错（0 条）", _out == [], titles(_out))

    print("")
    print("主题词口径")
    print("")

    _out, _ = run("河北呢", pdom_items=_nz)
    check("无主题词：无从判断 → 4 条全保留", len(_out) == 4, titles(_out))
    check("无主题词：official 不放行，降级 unknown（ADR-0090）",
          all(x["tier"] == "unknown" and not x["official"] for x in _out),
          [(x["domain"], x["tier"]) for x in _out])

    _out, _ = run("河北 高考赋分办法",
                  pdom_items=[item("https://www.hebeea.edu.cn/js.html",
                                   "2026年定向培养军士须知", "高考 招生"),
                              item("https://www.hebeea.edu.cn/fd.html",
                                   "河北省高考赋分办法", "赋分 折算")])
    check("强词压弱词：军士须知丢弃，只留赋分办法",
          len(_out) == 1 and "赋分办法" in _out[0]["title"], titles(_out))

    _out, _ = run("河北 高考赋分办法", pdom_items=None, official_items=None,
                  net_items=[item("https://www.bjeea.cn/a.html", "北京赋分政策", "赋分 折算")])
    check("他省考试院不升格：bjeea.cn 为 unknown",
          len(_out) == 1 and _out[0]["tier"] == "unknown",
          [(x["domain"], x["tier"]) for x in _out])

    print("")
    print("official 只看标题：正文顺带一句主题词不算对题（山东 sdzk.cn 线上实测）")
    print("")

    _wrong = item("https://www.sdzk.cn/art/2026/1/1/art_1.html",
                  "《山东省夏季高考调整优化实施方案》政策问答", "问答里提到 赋分 折算")
    _out, _ = run("山东 赋分政策", pdom_items=[_wrong])
    check("official 标题不含主题词 → 丢弃（正文有也不算）", _out == [], titles(_out))

    _out, _ = run("山东 赋分政策", net_items=[
        item("https://www.fdzcxy.edu.cn/sd.html", "山东省夏季高考调整优化实施方案政策问答",
             "问答里提到 赋分 折算")])
    check("同一条落在非官方域：仍用标题+正文，召回不丢", len(_out) == 1, titles(_out))

    print("")
    print("选科复测：同义写法、泛词、他省政府站（ADR-0091 复测）")
    print("")

    # 官方文件标题写「选考科目要求」，查询说「选科」——不同源就丢掉最对题的那份。
    _xka = item("https://www.hebeea.edu.cn/xk.html",
                "2024年拟在河北招生的普通高校招生专业选考科目要求", "选考科目 要求 清单")
    _out, _ = run("河北 选科要求", pdom_items=[_xka])
    check("同义词：查询「选科」命中官方标题「选考科目要求」",
          len(_out) == 1 and _out[0]["official"], titles(_out))

    # 「成人高考」含「高考」，但讲的是成考业务，不是高中选科。
    _ck = item("https://www.hebeea.edu.cn/ck.html", "成人高考--河北省教育考试院", "成人高考 报名")
    _out, _ = run("河北 高考选科政策", pdom_items=[_ck])
    check("泛词：只命中「高考」的成考栏目页丢弃", _out == [], titles(_out))
    _out, _ = run("河北 高考选科政策",
                  pdom_items=[item("https://www.hebeea.edu.cn/xk.html",
                                   "我省2025年高考统考考生选科报考工作安排", "选科 报考")])
    check("泛词：命中「选科」的官方通知保留",
          len(_out) == 1 and _out[0]["official"], titles(_out))

    # 说法别名（2026-12-16 线上实测补）：问法里没有表内词时 terms 为空，
    # 逐条过滤整体失效，「最新动态」「通知公告」这类首页栏目会以 official 进结果。
    check("别名：科目选择映射回选科",
          _ws._topic_terms("河北 科目选择") == ["选科", "选考"])
    check("别名：3+1+2 映射回选科",
          _ws._topic_terms("河北 3+1+2 怎么选") == ["选科", "选考"])
    _out, _ = run("河北 3+1+2 怎么选", pdom_items=[
        item("https://www.hebeea.edu.cn/news.html", "最新动态 - 河北省教育考试院", "栏目首页"),
        item("https://www.hebeea.edu.cn/tzgg.html", "通知公告--河北省教育考试院", "栏目首页"),
        item("https://www.hebeea.edu.cn/xk.html", "2024年拟在河北招生的高校选考科目要求", "选科 要求")])
    check("别名：栏目首页被丢、对题文件保留",
          len(_out) == 1 and "选考科目要求" in _out[0]["title"], titles(_out))
    _out, _ = run("河北 科目选择", pdom_items=[
        item("https://www.hebeea.edu.cn/zk.html", "2026年河北省高职单招报考须知", "单招 报考")])
    check("别名：单招报考须知不算选科主题", _out == [], titles(_out))

    # gov.cn 整域规则覆盖省级 *.gov.cn：河北题挂开封市政府、12371 党建网。
    _kf = item("https://www.kaifeng.gov.cn/a.html", "新高考成绩为什么要赋分？", "赋分 等级赋分")
    _out, _ = run("河北 再选科目 等级赋分", net_items=[_kf])
    check("他省政府站：开封市政府不进结果", _out == [], titles(_out))
    _out, _ = run("河北 再选科目 等级赋分",
                  net_items=[item("https://www.12371.gov.cn/a.html",
                                  "第三批新高考改革试点「3+1+2」选科模式首考", "选科 赋分")])
    check("非考试机构 gov.cn：12371 党建网不进结果", _out == [], titles(_out))
    _out, _ = run("河北 再选科目 等级赋分",
                  net_items=[item("https://app.www.gov.cn/a.html",
                                  "8省市发布高考综合改革方案 等级赋分", "赋分")])
    check("国家层面不误降：app.www.gov.cn 仍为 official",
          len(_out) == 1 and _out[0]["tier"] == "official",
          [(x["domain"], x["tier"]) for x in _out])

    # include_domains 不能外发裸 gov.cn：那等于「所有省政府站」，河北题因此检回
    # 福建教育厅问答、雄安官网。
    _out, _calls = run("河北 赋分政策", pdom_items=None)
    _lists = [c for c in _calls if c]
    check("外发域：整域 gov.cn 换成门户主机",
          all("gov.cn" not in c for c in _lists)
          and any("www.gov.cn" in c and "moe.gov.cn" in c for c in _lists), _calls)
    _out, _ = run("河北 赋分政策", net_items=[
        item("https://jyt.fujian.gov.cn/a.html", "福建省高考综合改革政策问答 赋分", "赋分")])
    check("他省教育厅：河北题直接丢弃", _out == [], titles(_out))
    _out, _ = run("福建 赋分政策", net_items=[
        item("https://jyt.fujian.gov.cn/a.html", "福建省高考综合改革政策问答 赋分", "赋分")])
    check("本省教育厅：福建题按别名认本省，保留 official",
          len(_out) == 1 and _out[0]["tier"] == "official",
          [(x["domain"], x["tier"]) for x in _out])


def matrix():
    print("")
    print("31 省矩阵：官方域必命中主题 + 省域/全网两段都走")
    print("")

    provs = list(_ws.province_official_map().keys())
    check("省域表覆盖 31 个省级区划", len(provs) == 31, len(provs))
    for p in provs:
        q = "%s 赋分政策" % p
        dom = _ws.official_domains_for([p])
        if not dom or not _ws.domain_in_province(dom[0], [p]):
            check("%s：省域表可用域" % p, False, dom)
            continue
        dom = dom[0]
        _noise = item("https://%s/zb.html" % dom, "%s教育考试院招标公告" % p,
                      "评卷技术服务 招标")
        _good = item("https://www.fdzcxy.edu.cn/%s.html" % p, "%s赋分政策解读" % p,
                     "赋分 等级赋分 折算")
        _bad = item("https://www.whxy.edu.cn/%s.html" % p, "%s高考报名须知转载" % p,
                    "高考 报名 流程")
        out, calls = run(q, pdom_items=[_noise], net_items=[_noise, _good, _bad])
        t = titles(out)
        # 与 search 内部口径一致：official 条目只看标题
        official_bad = [x["title"] for x in out
                        if x["tier"] == "official"
                        and not _ws._topic_hit(x, _ws._topic_terms(q), title_only=True)]
        ok = (not official_bad
              and not any("公告" in x["title"] for x in out)
              and any("赋分" in x["title"] for x in out)
              and all(x["tier"] != "official" for x in out if "fdzcxy" in x["domain"])
              and any(c is not None for c in calls) and None in calls
              and not any("edu.cn" in (c or []) for c in calls))
        check("%s：无「official 但不命中主题」，优题页 unknown 且在结果内" % p, ok,
              {"titles": t, "calls": calls, "official_bad": official_bad})


def alias_cases():
    """省份拼音别名交叉校验（ADR-0090）：别名不得撞上别省考试机构域名。"""
    import json
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "data", "province_official.json")
    d = json.load(io.open(p, encoding="utf-8"))
    # 每省考试机构域（domains）里出现的省名级段
    exam_domains = []
    for prov, row in d.items():
        for dom in (row.get("domains") or []):
            exam_domains.append((prov, dom))
    conflicts = []
    for prov, row in d.items():
        for alias in (row.get("aliases") or []):
            for other, dom in exam_domains:
                if other == prov:
                    continue
                if alias in dom:
                    conflicts.append("%s的别名 %s 出现在 %s 考试域 %s" % (prov, alias, other, dom))
    check("省份别名不撞他省考试机构域", not conflicts, conflicts[:5])
    bad = [(prov, a) for prov, row in d.items() for a in (row.get("aliases") or [])
           if not (isinstance(a, str) and a.islower() and 2 <= len(a) <= 16)]
    check("别名均为小写短串", not bad, bad)
    total = sum(len(row.get("aliases") or []) for row in d.values())
    check("别名总数 >= 30（覆盖重点地市）", total >= 30, total)


def main():
    print("联网主题逐条过滤 + 官方域收窄（ADR-0091/0089）")
    cases()
    engine_cases()
    grade_cases()
    matrix()
    alias_cases()
    print("")
    if FAIL:
        print("未通过 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
