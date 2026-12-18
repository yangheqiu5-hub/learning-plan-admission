"""G-13 后验：依据编号与职业编码的自洽性校验。

为什么要有这一层：提示词里已经写了「编号必须对应参考资料」「不得引入大典里
其他条目」，但实测会违反——架构师那次，参考资料里根本没有职业证据，模型照样
点了三个小类兄弟（4-04-05-06/09/10），还说「仅在参考资料 [1] 给定范围内」。
真实编号 + 无关结论，家长查不到，也看不出来。

所以这里做机械校验：不看模型怎么解释，只对两件事下判定——
①正文引用的 [n] 是否落在本轮证据条数之内；
②正文出现的职业编码是否都在本轮职业证据（含 occ-related 候选集）里出现过。

只记录、不篡改、不阻断流式（和 G-12 后验同一套做法）。要阻止只能靠重试，
那是下一步；先把违规率量出来，否则「已修复」是空话。
"""

import re

LOG = None  # 由 server 注入，避免本模块反向依赖日志配置

# [1] / [12]，方括号里纯数字才算编号；markdown 链接由上层先转换过。
# 只认 1-2 位：超过两位的「[123]」不会被剥离，会作为数字进 G-14 统计，
# 口径上宁可多一条「无出处数字」噪音，也不放过越界引用。
_REF_RE = re.compile(r"\[(\d{1,2})\]")
# 大典四级编码：4-04-05-01。前后不能再接数字或连字符，避免吃掉 2026-11-18 这种日期
_CODE_RE = re.compile(r"(?<![\d\-])(\d-\d{2}-\d{2}-\d{2})(?![\d\-])")
# 断句只看句号/分号/换行，逗号不切——一句话里的引用通常属于同一条依据
_SENT_RE = re.compile(r"[。；\n]")
# 「只是提一句、我没拿它当答案」的限定词。
_HEDGE = ("不是", "不能", "无法", "未收录", "没有收录", "查不到", "仅作",
          "不替代", "不可替代", "不代表", "不算", "并未", "没有对应")
# 但这些词一出现，说明已经不是在「提一句」而是在「转述条目内容」了。
# 加了「这也不是它本身」也不行——粘了定义和任务清单，实质上就是映射，
# 架构师那题就是这么绕过去的。
# 「从事 / 负责」是宽词，职业题里可能误伤正常建议；这里宁可误报，
# 因为该分支只在「本轮没有任何大典条目」时触发，误报代价只是多一行告警。
_PASTE = ("定义", "主要工作任务", "工作任务", "从事", "负责")


def codes_in(text):
    return set(_CODE_RE.findall(text or ""))


# 数字溯源（G-14）：正文里每个数字都该能在本轮资料（含 src/年份等元数据）里逐字
# 找到。实测 5 题政策问答 107 个数字里 27 个查无出处（专业数、年份、电话号都有），
# 提示词写了「不许编」也拦不住——数字可枚举，用代码核最便宜。
# 只比数字串：资料里「010-89193989」「2018-05-18」与正文的写法分隔符不同，逐字符
# 比对会把它们误判成自造。编号 [3] 不算数字（那归 check() 管）。
_NUM_RE = re.compile(r"\d+(?:\.\d+)?%?")
_REF_STRIP_RE = re.compile(r"\[\d{1,2}\]")
# 裸 URL（不带 Markdown 外壳）也要先剥掉再数数字：模型爱在正文里直接写
# 「https://yz.chsi.com.cn/kyzx/zcdh/200809/20080903/8145649.html」这种长链接，
# 路径里的 200809/20080903/8145649 会被 _NUM_RE 当成答案里写出的数字，
# G-14 报「查无出处」并补数字提示（2026-12-11 语料 2.8 实测：一题误报 6 个）。
_BARE_URL_STRIP_RE = re.compile(r"https?://[^\s)\]（）【】，。；、]+")
# ADR-0061：Markdown 链接整段（含标题）不算政策数字。「政策原文」清单（append_
# official_links）在 G-14 之前追加，URL 路径段（88114.html、content_2750413）和
# 标题里的文号（〔2014〕35 号、88414/88114 号文）都被当政策数字报警（2026-12-08
# 河北省题实测 7 处误警全来自挂链清单）。链接整段是代码兜底追加的文件名，
# 不是模型正文写的数字——正文数字溯源只管模型自己写出的口径。
_LINK_STRIP_RE = re.compile(r"\[[^\]]*\]\([^)]*\)")
# 小于 10 的纯数字（「3 门」「6 选 3」里的 3、6）单独出现太容易撞车，不作为违规；
# 但带单位/百分号的（「3 门」「6 选 3」）由正文语境决定，仍按数字处理——这里只放过
# 孤立的 1 位数标记，避免把「第一、第二」这类序号误判。
_ONE_DIGIT = re.compile(r"^\d$")


def _digits(text):
    return re.sub(r"[^0-9]", "", text or "")


def number_check(answer, evidence, extra=""):
    """返回正文里在资料中找不到的数字（含百分比）。extra 放档案等合法补充来源。"""
    text = _BARE_URL_STRIP_RE.sub(" ", _LINK_STRIP_RE.sub(
        "（官方原文链接）", _REF_STRIP_RE.sub(" ", answer or "")))
    # 逐字段比对，不把全部证据拼成一串：拼接会在字段边界造出不存在的数字
    # （前一条以 2024 结尾、后一条以 05 开头，正文写 4205 也能「对上」）。
    fields = []
    newest_year = 0
    for e in evidence or []:
        for k in ("content", "title", "src", "doc_no", "publish_date", "year", "org",
                  "section_title", "credibility"):
            v = str(e.get(k) or "")
            if v:
                fields.append(_digits(v))
        # 资料最新年份：用于豁免「未来年份提醒」（见下方 seen 循环）
        for k in ("year", "publish_date"):
            m = re.search(r"(20\d{2})", str(e.get(k) or ""))
            if m:
                newest_year = max(newest_year, int(m.group(1)))
    if extra:
        fields.append(_digits(str(extra)))
    seen, miss = set(), []
    for tok in _NUM_RE.findall(text):
        if tok in seen:
            continue
        seen.add(tok)
        d = _digits(tok)
        if not d or any(d in f for f in fields):
            continue
        if _ONE_DIGIT.match(tok):
            continue
        # 2026-12-18 P5：未来年份豁免——「2027 年及以后以当年官方公布为准」这类
        # 提醒句里的年份不可能是政策事实，资料里当然没有（2026-12-18 实测
        # 幼小初政策题两题各误报一次「2027」）。只豁免**大于资料最新年份**的
        # 4 位年份；往年年份（如资料 2026 却写 2019 的规定）照常报。
        if newest_year and re.fullmatch(r"20\d{2}", tok) and int(tok) > newest_year:
            continue
        miss.append(tok)
    return {"numbers": len(seen), "untraceable": miss}


def _is_occ(e):
    """这条证据是不是职业类（大典条目或相近职业候选集）。"""
    src = str(e.get("source") or "")
    cid = str(e.get("chunk_id") or "")
    return src.startswith("occupation") or cid.startswith("occ")


def allowed_codes(evidence):
    """本轮允许引用的职业编码 = 职业类证据的标题与正文里实际出现过的编码。

    只看职业类证据：非职业语料（政策/选科文件）里若出现编码不纳入白名单，
    宁可判 unknown，也不让非职业文档给职业编码背书；目前语料按库分离，很少触发。
    """
    out = set()
    for e in evidence or []:
        if not _is_occ(e):
            continue
        out |= codes_in(e.get("title"))
        out |= codes_in(e.get("content"))
    return out


def check(answer, evidence, career=False):
    """返回违规明细。career=True 表示这道题按职业题在答（期望有职业证据兜底）。"""
    ev = evidence or []
    text = answer or ""
    refs = [int(m) for m in _REF_RE.findall(text)]
    codes = codes_in(text)
    has_occ = any(_is_occ(e) for e in ev)
    allow = allowed_codes(ev)

    res = {
        "refs": len(refs),
        "codes": len(codes),
        "code_list": sorted(codes),
        "out_of_range": sorted({n for n in refs if n < 1 or n > len(ev)}),
        "unknown_codes": [],
        "occ_missing": False,
        "bare_codes": [],
        "mismatch": [],
        "ok": True,
    }

    # ①只校验「本轮给了职业证据」的情形：政策类问题本来就没有职业编码，
    #   拿一条大典条目去比是误伤。
    if has_occ:
        res["unknown_codes"] = sorted(codes - allow)
        # ②句子级：同一句既点了编码又挂了 [n]，该编码必须出现在 evidence[n] 里。
        #   能抓住「相近职业表整段挂在一个 RAG 片段编号上」这类错配。
        # 证据 id 正常由 /api/prepare 写成 1 基序号；但 chat/report 信任客户端
        # 传来的 evidence，旧会话回放可能没有 id——此时按列表序号回退，
        # 否则整段错配检测会静默空转。
        by_id = {}
        missing_id = 0
        for i, e in enumerate(ev, 1):
            raw = e.get("id")
            if raw in (None, ""):
                raw = i
                missing_id += 1
            try:
                by_id[int(raw)] = e
            except (TypeError, ValueError):
                continue
        if LOG and missing_id:
            LOG.warning("[refcheck] G-13 证据缺 id，按列表序号回退（%d 条）", missing_id)
        for sent in _SENT_RE.split(text):
            cs = codes_in(sent)
            if not cs:
                continue
            for n in _REF_RE.findall(sent):
                e = by_id.get(int(n))
                if not e:
                    continue
                blob = "%s\n%s" % (e.get("title") or "", e.get("content") or "")
                for c in sorted(cs):
                    if c not in blob:
                        res["mismatch"].append("%s→[%s]" % (c, n))

    # ③职业题但本轮没有任何大典条目：只要有一句是「赤裸地用编码下结论」就告警。
    #   带着限定词的句子（「它们不是架构师本身，不能替代作答」）不算——那是诚实引用，
    #   不是拿另一个职业顶替。
    if career and codes and not has_occ:
        bare = []
        for s in _SENT_RE.split(text):
            cs = codes_in(s)
            if not cs:
                continue
            # 转述了定义/任务 → 不管有没有加限定词，都算映射
            if any(w in s for w in _PASTE):
                bare.append(s)
            elif not any(h in s for h in _HEDGE):
                bare.append(s)
        res["bare_codes"] = sorted({c for s in bare for c in codes_in(s)})
        res["occ_missing"] = bool(bare)

    res["mismatch"] = sorted(set(res["mismatch"]))
    res["ok"] = not (res["out_of_range"] or res["unknown_codes"]
                     or res["occ_missing"] or res["mismatch"])
    return res


def correction(rid, r, evidence):
    """不自洽时给家长看的更正块（确定性文字，不交给模型）。

    流式已经把话说出去了，收不回来。所以宁可在末尾明确更正，也不能让一句
    「大典就是这么写的」带着不存在的编码留在页面上。用户口径：没有就直说没有，
    不能映射到其他词条，不能胡编乱造。
    """
    if not r or r.get("ok"):
        return ""
    bits = []
    if r.get("occ_missing"):
        bits.append(
            "本问的参考资料里**没有**该说法对应的大典条目（没有定义与主要工作任务原文）；"
            "上文把 %s 当成大典结论讲的部分没有依据，应以「《中华人民共和国职业分类大典"
            "（2022 年版社会公示稿）》没有收录这个说法对应的职业」为准，不拿别的职业条目替代。"
            % ("、".join(r.get("bare_codes") or r.get("code_list") or []) or "这些编码")
        )
    if r.get("unknown_codes"):
        bits.append("上文提到的 %s 在【参考资料】里没有出现过，不能当作依据。"
                    % "、".join(r["unknown_codes"]))
    if r.get("out_of_range"):
        bits.append("上文引用的编号 %s 超出本轮参考资料范围（本轮共 %d 条）。"
                    % ("、".join("[%d]" % n for n in r["out_of_range"]), len(evidence or [])))
    if r.get("mismatch"):
        bits.append("上文把 %s 挂在并不包含它的编号上，那处引用对不上。"
                    % "、".join(r["mismatch"][:4]))
    if not bits:
        return ""
    # 违规日志只在 report() 记一次：这里再记会让按日志条数统计的违规率翻倍
    return "\n\n> **依据更正**：" + "".join(bits) + "上文涉及无依据编码的部分请忽略。\n"


def report(rid, answer, evidence, career=False, extra=""):
    """记一条 G-13 日志，返回 check() 的结果。违规时用 warning，便于 grep 统计。

    G-14 数字溯源搭同一班车：只记录，不改 ok（ok 的语义仍是「编号/编码自洽」，
    qc_refs.py 的 18 条断言依赖这个语义）。
    """
    r = check(answer, evidence, career=career)
    nc = number_check(answer, evidence, extra=extra)
    r["numbers"] = nc["numbers"]
    r["untraceable"] = nc["untraceable"]
    if nc["untraceable"]:
        if LOG:
            LOG.warning("[%s] G-14 数字溯源 | %d 个数字里 %d 个在资料里找不到：%s",
                        rid, nc["numbers"], len(nc["untraceable"]),
                        "、".join(nc["untraceable"][:8]))
    elif nc["numbers"] and LOG:
        LOG.info("[%s] G-14 数字溯源 | %d 个数字全部能在资料里对上", rid, nc["numbers"])
    if r["ok"]:
        if LOG:
            LOG.info("[%s] G-13 依据自洽 | 编号 %d 处 | 职业编码 %d 个 | 全部落在本轮证据内",
                     rid, r["refs"], r["codes"])
        return r
    bits = []
    if r["out_of_range"]:
        bits.append("编号越界 %s（本轮 %d 条）" % (r["out_of_range"], len(evidence or [])))
    if r["unknown_codes"]:
        bits.append("资料里没有的编码 %s" % (r["unknown_codes"],))
    if r["mismatch"]:
        bits.append("编码与所标编号不同源 %s" % ("；".join(r["mismatch"][:3]),))
    if r["occ_missing"]:
        bits.append("职业题但本轮无任何职业证据，仍写了 %d 个编码" % r["codes"])
    if LOG:
        LOG.warning("[%s] G-13 依据不自洽 | %s", rid, " | ".join(bits))
    return r


def number_correction(rid, r, evidence):
    """G-14 的可见出口：正文数字查无出处时，末尾补一句确定性提示（不改原文）。

    为什么补在最末而不是回炉重写：流式已经输出，重写要再花一次模型调用且不保证
    不再编（F5 的范围）。这里只做一句通用声明（不点名哪几个数字，避免把内部核对
    细节铺给家长），与 G-13 的更正块同一套取舍。

    声明口径（2026-12-10 语料 2.5 实测收口）：**正文零引用时不得说「检索资料生成」**。
    学科方法/教养类题本地无对口语料，模型是纯通识在答（G-13 refs=0），此前却印着
    「本次答案由 AI 检索资料生成」——拿通识冒充有据。零引用 → 如实说通识分析；
    有引用但数字查无出处 → 沿用原检索声明（那题确实有据，声明针对数字）。

    文案口径（2026-12-11 N 层实测收口）：固定说明块不得出现「检索」二字。
    PRD 6.1 明确回答正文不得出现「检索」「资料库」「覆盖范围」等内部词，
    N 层 18 条实测 2 条命中本块（N-01 / N-04），属固定文案违规，不是模型偶发。
    「由 AI 检索资料生成」改为「参考本地资料与公开信息生成」，语义不变、去内部词。
    """
    miss = list((r or {}).get("untraceable") or [])
    if not miss or not evidence:
        return ""
    if LOG:
        LOG.warning("[%s] G-14 追加数字提示 %d 处", rid, len(miss))
    # refs 从 r 里取；number_check() 的返回值没有 refs（问诊流路径直传 _nc），
    # 此时 r 也没有 answer 可数——所以调用方传 answer 时按正文数，两种入口都覆盖。
    refs = (r or {}).get("refs")
    if refs is None:
        refs = len(_REF_RE.findall(str((r or {}).get("answer") or "")))
    if int(refs or 0) == 0:
        return ("\n\n> **说明**：本答案为 AI 通识分析，未引用本地资料；"
                "涉及具体政策请以官方公布为准。\n")
    return ("\n\n> **说明**：本次答案参考本地资料与公开信息生成，"
            "涉及相关政策的判断请以当年官方公布为准。\n")
