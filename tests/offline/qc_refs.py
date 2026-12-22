"""G-13 依据自洽校验的单元验收（core/refcheck.py）。

为什么单独测：这套校验本身如果写错，会出现两种都很糟的后果——
漏判（违规照旧，日志一片绿，等于没做）和误判（政策类回答被当成「编造编码」，
告警淹没用）。所以先拿人造样本把边界钉住，再去看真实回答。
"""

import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from core import refcheck  # noqa: E402

FAIL = []


def check(title, ok, detail=""):
    print(("  ✅ " if ok else "  ❌ ") + title + ("" if ok else "：" + str(detail)[:160]))
    if not ok:
        FAIL.append(title)


def ev(i, source, chunk, title, content):
    return {"id": i, "source": source, "chunk_id": chunk, "title": title, "content": content}


# 一套典型职业题证据：1 条 RAG 政策片段 + 1 条大典条目 + 1 条相近职业候选集
CARER_EV = [
    ev(1, "选科", "adm-006-03", "选科要求-工学", "计算机类要求物理与化学。"),
    ev(2, "occupation", "occ:4-04-05-01", "4-04-05-01 计算机程序设计员",
       "定义：从事计算机和移动终端应用程序设计、编制工作的人员。"),
    ev(3, "occupation-related", "occ-related:4-04-05-01",
       "相近职业候选集：4-04-05-01 计算机程序设计员",
       "同一个说法还会指到这些职业：2-02-10-03 计算机软件工程技术人员；"
       "同一小类下的其他职业：4-04-05-02 计算机软件测试员、4-04-05-03 计算机程序设计员助理。"),
]


def main():
    print("G-13 依据自洽校验")
    print("")

    # ①干净样本：引用的编码与编号都合法
    a = "程序员对应 4-04-05-01 计算机程序设计员[2]。软件工程技术人员是另一个职业[3]。"
    r = refcheck.check(a, CARER_EV, career=True)
    check("合法引用判为自洽", r["ok"], r)

    # ②越界编号：[9] 但本轮只有 3 条
    r = refcheck.check("他的工作任务包括编写代码[9]。", CARER_EV, career=True)
    check("编号超出证据条数被告警", 9 in r["out_of_range"], r["out_of_range"])

    # ③资料里没有的编码（架构师那次的原型：四个编码里三个是模型自选）
    a = ("相近职业候选集仅在参考资料 [1] 给定范围内，如 4-04-05-06 区块链应用操作员、"
         "4-04-05-09 信息系统适配验证师、4-04-05-10 数字孪生应用技术员。")
    r = refcheck.check(a, CARER_EV, career=True)
    check("资料没给的编码被告警",
          set(r["unknown_codes"]) == {"4-04-05-06", "4-04-05-09", "4-04-05-10"}, r["unknown_codes"])

    # ④整段相近职业挂在一个不相干的 RAG 编号上
    r = refcheck.check("相近职业还包括 4-04-05-02 计算机软件测试员[1]。", CARER_EV, career=True)
    check("编码与所标编号不同源被告警", "4-04-05-02→[1]" in r["mismatch"], r["mismatch"])

    # ⑤职业题但本轮没有任何职业证据，却写了编码 → 这是「凭空引入」的信号
    a = "最接近的方向是 2-02-10-03 计算机软件工程技术人员[1]。"
    r = refcheck.check(a, CARER_EV[:1], career=True)
    check("职业题无职业证据却写编码被告警", r["occ_missing"], r)

    # ⑥政策类问题不适用：没给职业证据、也没写编码 → 不告警
    r = refcheck.check("北京等级考赋分按排名换算[1]。", CARER_EV[:1], career=False)
    check("政策类干净回答不误伤", r["ok"], r)

    # ⑦政策类回答里顺手提了职业名但没写编码 → 不告警（不该逼模型写编码）
    r = refcheck.check("想当程序员可以选物理[1]。", CARER_EV[:1], career=False)
    check("只写职业名不写编码不误伤", r["ok"], r)

    # ⑧日期不能被当成职业编码
    r = refcheck.check("2026-11-18 发布，2026-11-18-01 不是编码。", CARER_EV, career=False)
    check("日期不误判为职业编码", r["codes"] == 0, r["codes"])

    # ⑨编码前后粘连也不认
    r = refcheck.check("编号 14-04-05-01 与 4-04-05-011。", CARER_EV, career=False)
    check("粘连编码不误判", r["codes"] == 0, r["codes"])

    # ⑪无证据、无编号的纯建议回答
    r = refcheck.check("建议先了解孩子的学科强项。", [], career=False)
    check("无证据时不误判", r["ok"] and r["refs"] == 0, r)

    # ⑫诚实引用不算违规：写了「没有收录」并注明那几个编码「不是它本身、不能替代作答」
    #   —— 这正是我们要的行为，不能告警。
    honest = ("大典（2022 年版社会公示稿）没有收录「架构师」这个职业名。\n"
              "同属 4-04-05 的有 4-04-05-06 区块链应用操作员[1]，"
              "但它们不是「架构师」本身，不能替代作答。")
    r = refcheck.check(honest, CARER_EV[:1], career=True)
    check("带限定词的诚实引用不误判", r["ok"], r)

    # ⑬同一题的错版本：赤裸地把别的条目当答案主体 → 必须告警
    bare = ("大典里最接近「架构师」的是 4-04-05-06 区块链应用操作员[1]。\n"
            "它主要从事区块链系统的应用操作。")
    r = refcheck.check(bare, CARER_EV[:1], career=True)
    check("拿别的条目顶替被告警", r["occ_missing"] and "4-04-05-06" in r["bare_codes"], r)

    # ⑭加了限定词但转述了定义/任务 —— 仍然算映射（架构师那题的第二种绕法）
    sneaky = ("资料里收录了 4-04-05-09 信息系统适配验证师，它定义为「从事信息系统基础环境、"
              "终端、安全体系、业务系统的适配、测试、调优等工作的人员」。这也不是架构师本身的定义。")
    r = refcheck.check(sneaky, CARER_EV[:1], career=True)
    check("带限定词但转述定义仍被告警", r["occ_missing"], r)

    # ⑮只写「同小类还有 X」+ 限定词，不转述内容 → 不告警
    only_names = "同一小类还有 4-04-05-06 区块链应用操作员、4-04-05-09 信息系统适配验证师，它们不是架构师本身。"
    r = refcheck.check(only_names, CARER_EV[:1], career=True)
    check("只点名不转述不误判", r["ok"], r)

    print("")
    print("G-13 依据更正块（流式地说出去了，只能事后更正）")
    print("")

    r = refcheck.check("程序员对应 4-04-05-01[2]。", CARER_EV, career=True)
    check("自洽时不追加更正块", refcheck.correction("t1", r, CARER_EV) == "", r)

    a = "大典里最接近的是 4-04-05-06 区块链应用操作员[1]。"
    r = refcheck.check(a, CARER_EV[:1], career=True)
    fix = refcheck.correction("t2", r, CARER_EV[:1])
    check("无职业证据时更正块说明「没有收录」",
          "没有收录" in fix and "4-04-05-06" in fix, fix[:120])
    check("更正块不把错编码当结论", "请忽略" in fix, fix[-40:])

    r = refcheck.check("任务包含编写代码[9]。", CARER_EV, career=True)
    fix = refcheck.correction("t3", r, CARER_EV)
    check("编号越界的更正块写出实际条数", "[9]" in fix and "共 3 条" in fix, fix[:120])

    r = refcheck.check("4-04-05-02 计算机软件测试员[1]。", CARER_EV, career=True)
    fix = refcheck.correction("t4", r, CARER_EV)
    check("引用错配的更正块指出对不上", "对不上" in fix, fix[:120])

    print("")
    print("ADR-0061 省份槽位与挂链过滤（问题问河北时绝不挂北京的文件）")
    print("")

    from core.child import explicit_province  # noqa: E402
    from server import _province_gap, append_official_links  # noqa: E402

    # ⑯省份槽位：全称/裸词/双省/无省份
    check("省份槽位：河北省题抽出河北", explicit_province("河北省采用哪一种选科模式") == ["河北"])
    check("省份槽位：北京和河北对比两省都算点名",
          explicit_province("北京和河北哪个是3+3") == ["北京", "河北"])
    check("省份槽位：无省份返回空", explicit_province("孩子选科怎么选") == [])
    check("省份槽位：上海市裸词命中", explicit_province("上海的高考政策") == ["上海"])

    # ⑰省份缺口：证据标题归属判定（名单提及不算覆盖，标题才算）
    ev_prov = [{"title": "1.1 北京的制度定性", "file_name": "04-029.md"},
               {"title": "模式总览", "file_name": "02-012.md"}]
    check("省份缺口：证据无河北标题判缺口", _province_gap("河北省采用哪一种选科模式", ev_prov) == ["河北"])
    ev_prov_hb = ev_prov + [{"title": "河北省选考要求解读", "file_name": "hebei.md"}]
    check("省份缺口：标题有河北不算缺口", _province_gap("河北省采用哪一种选科模式", ev_prov_hb) == [])

    # ⑱挂链省份过滤（2026-12-08 河北省题实测：模型对比北京引用 [12]，
    #   兜底挂链把北京 88414 文件列进了「政策原文」清单）
    ev_links = [
        {"id": 12, "title": "1.1 北京的制度定性", "links": [
            {"url": "https://www.bjeea.cn/html/gkgz/tzgg/2026/0505/88114.html",
             "no": "北京市 2026 年招生规定（88414/88114 号文）"}]},
        {"id": 4, "title": "政策源头", "links": [
            {"url": "http://www.gov.cn/gongbao/content/2014/content_2750413.htm",
             "no": "国发〔2014〕35号"}]},
        {"id": 9, "title": "河北官方", "web": True, "tier": "official", "links": [
            {"url": "http://jw.hebei.gov.cn/x/2026.html", "no": "河北省教育厅 2026"}]},
    ]
    links_body = "河北省实行3+1+2 [4] [9]。北京对比是3+3 [12]。"
    out_hb = append_official_links(links_body, ev_links, "河北省采用哪一种选科模式")
    check("挂链过滤：河北题不挂北京文件", "bjeea.cn" not in out_hb, out_hb)
    check("挂链过滤：国家文件放行", "content_2750413" in out_hb, out_hb)
    check("挂链过滤：河北官方文件放行", "hebei.gov.cn" in out_hb, out_hb)
    check("挂链过滤：双省点名北京文件放行",
          "bjeea.cn" in append_official_links(links_body, ev_links, "北京和河北哪个是3+3"))
    check("挂链过滤：无省份问题不过滤",
          "bjeea.cn" in append_official_links(links_body, ev_links, "孩子选科怎么选"))
    # ⑳ADR-0075：问题没点名省份时，用档案省份兜底过滤他省官方链接。
    #   实测 2026-12-09 北京题挂到湖南/河南考试院文件（本地题没提省份）。
    check("挂链过滤：问题无省份但档案北京，不挂河北文件、放行北京与国家文件",
          "hebei.gov.cn" not in append_official_links(links_body, ev_links,
                                                     "孩子选科怎么选", ["北京"])
          and "bjeea.cn" in append_official_links(links_body, ev_links,
                                                 "孩子选科怎么选", ["北京"]))
    # ㉑ADR-0082 省份缺口联网轮补链：2026-12-08 同题两次，一次只挂「国发〔2014〕35号」
    #   一条泛链接、一次挂 5 条——搜到的广东官方页没被正文点名就进不了清单。
    ev_gap_links = [
        {"id": 1, "title": "1.1 模式总览对比", "links": [
            {"url": "http://www.gov.cn/gongbao/content/2014/content_2750413.htm",
             "no": "国发〔2014〕35号"}]},
        {"id": 2, "web": True, "tier": "official", "title": "高考志愿填报系列问答",
         "links": [{"url": "https://eea.gd.gov.cn/index/xgkgg/content/post_3957207.html",
                    "title": "高考志愿填报系列问答 广东省教育考试院"}]},
        {"id": 3, "web": True, "tier": "official", "title": "北京市 2026 年招生规定",
         "links": [{"url": "https://www.bjeea.cn/html/gkgz/tzgg/2026/0505/88114.html",
                    "title": "北京市 2026 年招生规定"}]},
    ]
    out_gap = append_official_links("广东实行3+1+2，共12种组合。", ev_gap_links,
                                    "广东采用哪一种选科模式")
    check("ADR-0082：正文零引用也补广东官方页", "eea.gd.gov.cn" in out_gap, out_gap)
    check("ADR-0082：补链不挂他省官方页（泛国家页也不补）",
          "bjeea.cn" not in out_gap and "content_2750413" not in out_gap, out_gap)
    # 不写死省份/题面：河北的赋分题、库内证据（非联网）也按同一张省域表补链
    ev_hb_gap = [{"id": 5, "title": "河北省教育厅 2026 年选科通知",
                  "links": [{"url": "http://jw.hebei.gov.cn/x/2026.html",
                             "no": "河北省教育厅 2026 年选科通知"}]}]
    check("ADR-0082：其他省份/其他选科题同样补链",
          "hebei.gov.cn" in append_official_links("河北实行3+1+2。", ev_hb_gap, "河北的赋分怎么算"))
    # 补链只在问题点名省份时做；档案省只用于过滤，不因档案去补链（ADR-0075 口径不变）
    check("ADR-0082：问题没点名省份不按档案补链",
          append_official_links("选科按3+1+2。", ev_gap_links, "孩子选科怎么选", ["广东"]) == "")

    # ㉒ADR-0076 实体缺口判据收窄 + 查询词去硬编码省（2026-12-09 审查：
    #   Q1「考分数高就能报考目标专业」、Q4「不确定未来专业」被当实体触发联网）
    from server import _entity_gap, entity_gap_query  # noqa: E402
    check("实体缺口：'报考目标专业'不产生实体",
          _entity_gap("高考分数高就能报考目标专业吗？", []) == [])
    check("实体缺口：'不确定未来专业'不产生实体",
          _entity_gap("不确定未来专业报考方向，怎么选科能留足选择余地？", []) == [])
    check("实体缺口：院校噪声剥净 → 北京大学",
          _entity_gap("孩子想考北京大学，需要选什么科目？", []) == ["北京大学"])
    check("实体缺口：'在北京上大学'不当院校名",
          _entity_gap("孩子在北京上大学，选什么科目？", []) == [])
    check("实体缺口：真专业名保留（读临床医学专业）",
          _entity_gap("读临床医学专业要选什么科目？", []) == ["临床医学专业"])
    check("实体缺口：'就一定能学好专业'不被当成实体（2026-12-11 语料 2.7 实测）",
          _entity_gap("满足选科要求就一定能学好专业？", []) == [])
    check("实体缺口：'想进高新技术行业…'不产生实体",
          _entity_gap("想进高新技术行业必须选物理和化学吗？", []) == [])
    check("实体缺口：'人工智能专业'不被误杀（泛词子串匹配的边界）",
          _entity_gap("想学人工智能专业怎么选？", []) == ["人工智能专业"])
    check("实体缺口：'想学电子信息专业'保留",
          _entity_gap("想报电子信息专业要选什么科目？", []) == ["电子信息专业"])
    check("实体缺口：_policy_need 口径只认院校（majors=False 不报专业）",
          _entity_gap("读临床医学专业要选什么科目？", [], majors=False) == [])
    check("实体缺口查询词：问题没点名省时不拼省名",
          entity_gap_query("临床医学专业要什么选科", ["临床医学专业"]) == "临床医学专业 选考科目要求")
    check("实体缺口查询词：点名河北只拼河北、不出现北京",
          entity_gap_query("河北临床医学专业要什么选科", ["临床医学专业"]) == "河北 临床医学专业 选考科目要求")
    _server_src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "server.py"),
                       encoding="utf-8").read()
    check("实体缺口：源码不再硬编码「选考科目要求 北京」",
          "选考科目要求 北京" not in _server_src)

    # ⑲G-14 链接豁免：挂链清单（URL 与标题文号）不算政策数字；正文自造数字照报
    linky = ("河北省实行3+1+2，共12种组合[4]。\n\n---\n\n**政策原文**\n"
             "- [国发〔2014〕35号](http://www.gov.cn/gongbao/content/2014/content_2750413.htm)\n"
             "- [北京市 2026 年招生规定（88414/88114 号文）](https://www.bjeea.cn/x/2026/0505/88114.html)")
    ev_num = [{"id": 4, "title": "模式总览", "content": "3+1+2 12种组合", "src": ""}]
    r = refcheck.number_check(linky, ev_num)
    check("G-14：挂链清单的 URL 与文号不再误报", not r["untraceable"], r)
    r2 = refcheck.number_check("2027年将实施新的25种组合[4]。\n- [国发〔2014〕35号](http://gov.cn/x/2750413.htm)", ev_num)
    check("G-14：正文自造数字仍然照报", "2027" in r2["untraceable"] and "25" in r2["untraceable"], r2)

    print("")
    print("ADR-0062 正文链接白名单（模型自造网址必须剥除）")
    print("")

    from server import sanitize_links, LinkGuard  # noqa: E402

    _ev_official = [{"id": 1, "links": [{"url": "https://www.bjeea.cn/a.html", "title": "北京规定"}]}]

    # 2026-12-08 实测：桥接挂掉走 mock，模型硬答北京高考并自造 gaokao.cn 假链接，
    # 还模仿代码的「政策原文（可点开核对）」标题
    _fake = ("结论…\n\n---\n\n**政策原文（可点开核对）**\n"
             "- [北京新高考政策解读](https://www.gaokao.cn/x.html)\n\n"
             "> **说明**：本次答案由 AI 检索资料生成。\n")
    _o, _n = sanitize_links(_fake, _ev_official)
    check("自造链接（gaokao.cn）被剥除", "gaokao" not in _o, _o)
    check("越权模仿的「政策原文」标题整段清除（连同其伪标题文字）",
          "政策原文" not in _o and "北京新高考政策解读" not in _o, _o)
    # 但正文里普通句子中的链接被剥时，文字必须留下（只是不能点）
    _inline, _ = sanitize_links("详见[某某解读](https://www.gaokao.cn/z.html)一文。", _ev_official)
    check("正文内联链接剥壳后保留文字", "某某解读" in _inline and "gaokao" not in _inline, _inline)

    _ev2 = [{"id": 1, "links": [{"url": "https://www.bjeea.cn/html/a.html", "title": "北京"}]}]
    check("官方链接原样保留",
          "bjeea.cn/html/a.html" in sanitize_links("[北京](https://www.bjeea.cn/html/a.html)", _ev2)[0])
    check("同官方站点其它路径放行",
          sanitize_links("[北京](https://www.bjeea.cn/other/x.html)", _ev2)[1] == 0)
    check("无证据时任何链接都剥",
          sanitize_links("见[某文](https://x.com/a)", [])[1] == 1)
    check("裸 URL 白名单外被删",
          sanitize_links("参考 https://www.gaokao.cn/abc 吧", _ev2)[1] == 1)

    _g = LinkGuard(_ev2)
    _parts = [_g.feed("先说结论："), _g.feed("北京 3+3。"),
              _g.feed("\n\n---\n\n**政策原文（可点开核对）**\n- [假](https://www.gaokao.cn/y.html)\n"),
              _g.feed("继续正文。")]
    _parts.append(_g.flush())
    _streamed = "".join(_parts)
    check("流式守卫：自造链接不落屏", "gaokao" not in _streamed and "政策原文" not in _streamed, _streamed)
    check("流式守卫：正文首尾完整", "先说结论" in _streamed and "继续正文" in _streamed, _streamed)

    print("")
    print("ADR-0063 追问轮查询补主语 + 官方域相关性门槛")
    print("")

    from core.websearch import is_short_followup, followup_query, _topic_terms, _topic_hit  # noqa: E402
    from core import websearch as _ws  # noqa: E402

    # 2026-12-08 14:13 实测：先问「北京采用哪一种选科模式」，追问「河北呢」——
    # 联网拿「河北呢」原文去搜，命中「河北省第四次全国农业普查」「河北大学新闻」，
    # 角标 [4][5] 全挂在无关内容上。
    check("短追问：「河北呢」判为需补主语", is_short_followup("河北呢"))
    check("短追问：「那浙江呢」同样", is_short_followup("那浙江呢"))
    check("短追问：自带主题的「河北选科怎么选」不补",
          not is_short_followup("河北选科怎么选"))
    check("短追问：带学科的完整问句不补（12 字那次误判）",
          not is_short_followup("小学三四年级语文怎么规划"))
    check("追问改写：「河北呢」+ 上文补出选科",
          "选科" in followup_query("河北呢", "北京采用哪一种选科模式"))
    check("追问改写：不带入上文省份（避免又搜回北京）",
          "北京" not in followup_query("河北呢", "北京采用哪一种选科模式"))
    check("追问改写：无上文时原样返回",
          followup_query("河北呢", "") == "河北呢")

    # 主题门槛（ADR-0091 起逐条核，不再整批放行）：官方域有结果但文不对题 → 丢该条
    _bad = [{"title": "河北省第四次全国农业普查", "content": "农业普查"},
            {"title": "向新时代报告①河大百年", "content": "河北大学"}]
    check("相关性：河北农普/河大 ≠ 选科主题",
          not _topic_hit(_bad[0], _topic_terms("河北呢 选科")))
    check("相关性：真选科内容通过",
          _topic_hit({"title": "河北省公布高考改革实施方案", "content": "3+1+2 选科"},
                     _topic_terms("河北呢 选科")))
    check("相关性：查询无主题词时无从判断（terms 空）", _topic_terms("河北呢") == [])
    # ADR-0081：edu.cn 整域覆盖所有高校（含独立学院/转载站），不能当官方域；
    # 问某省时他省考试院域也不升格，否则河北题挂北京文件。
    check("官方域：edu.cn 规则被忽略",
          "edu.cn" not in _ws._official_rules({"official_domains": ["gov.cn", "edu.cn"]}))
    check("官方域：问河北时北京域不升格",
          _ws._official_for(["河北"], ["gov.cn", "bjeea.cn", "moe.gov.cn"],
                            ["hebeea.edu.cn"]) == ["gov.cn", "moe.gov.cn", "hebeea.edu.cn"])
    check("主题词：赋分压过高考试题", _topic_terms("河北 高考赋分办法") == ["赋分"])

    print("")
    print("ADR-0064 追问还原成完整问句（检索每轮重新开始）")
    print("")

    from core.websearch import resolve_query  # noqa: E402

    # 2026-12-08 实测：不还原时「河北呢」三字直接进检索，8 段证据里 5 段是
    # 「北京的制度定性」，角标 [1][5] 全挂在北京文件上。
    _r, _c = resolve_query("河北呢", "北京采用哪一种选科模式")
    check("还原：河北呢 + 北京选科上文 → 完整问句",
          _r == "河北采用哪一种选科模式" and _c, _r)
    _r, _ = resolve_query("那浙江呢", "北京采用哪一种选科模式")
    check("还原：那浙江呢 → 浙江…", _r == "浙江采用哪一种选科模式", _r)
    _r, _ = resolve_query("河北呢", "北京高考赋分怎么算")
    check("还原：不同上文同样生效", _r == "河北高考赋分怎么算", _r)
    # 上文双省时不做替换（否则「广东和广东哪个是3+3」语义全错）
    _r, _ = resolve_query("广东呢", "北京和上海哪个是3+3")
    check("还原：上文双省不替换（避免语义错乱）", "广东和广东" not in _r, _r)
    # 自带主题的完整问句不动
    check("还原：完整问句不动",
          resolve_query("河北选科怎么选", "北京采用哪一种选科模式") == ("河北选科怎么选", False))
    check("还原：无上文不动", resolve_query("河北呢", "") == ("河北呢", False))

    # 追问轮不再走 pick=False 裸检索（v9 §5 分支已退役）。
    # 只查 prepare 段：报告重检索（_report_evidence）仍用 pick=False，那是另一条链路。
    import server as _svrsrc
    _src = __import__("inspect").getsource(_svrsrc.Handler.do_POST)
    _prepare_seg = _src[_src.index('path == "/api/prepare"'):]
    _prepare_seg = _prepare_seg[:_prepare_seg.index('path == "/api/report/prepare"')]         if 'path == "/api/report/prepare"' in _prepare_seg else _prepare_seg
    # 只看非注释代码行：本次改动的说明注释里会提到 pick=False 这个历史写法
    _code_only = "\n".join(ln for ln in _prepare_seg.splitlines()
                           if not ln.strip().startswith("#"))
    check("prepare 不再有追问轮 pick=False 裸检索", "pick=False" not in _code_only)
    check("prepare 每轮都走完整 rag_search（含挑证）",
          "rag_search(" in _prepare_seg and "cached_evidence(" not in _prepare_seg)

    print("")
    print("ADR-0065 追问还原必须对所有省份通用 + 多级追问链")
    print("")

    from core.websearch import resolve_context, PROVINCE_SEQ as _PS  # noqa: E402

    # 共性问题：不能只对河北生效。对全部省级区划逐一验证。
    _chain = ["北京采用哪一种选科模式"]
    _bad = []
    for _pv in _PS:
        if _pv in ("北京",):
            continue
        _got, _used, _ch = resolve_context("%s呢" % _pv, _chain)
        if not _ch or _pv not in _got or "选科" not in _got:
            _bad.append((_pv, _got))
    check("通用性：全部 %d 个省份追问都能还原出带主题的查询" % (len(_PS) - 1),
          not _bad, str(_bad[:3]))

    # 多级追问链：北京… → 河北呢 → 河南呢，紧邻上文本身零主题
    _multi = ["河北呢", "北京采用哪一种选科模式"]
    _got, _used, _ch = resolve_context("河南呢", _multi)
    check("多级追问：河南呢 跳过零主题的「河北呢」找到真正主语",
          _got == "河南采用哪一种选科模式" and _used == "北京采用哪一种选科模式", _got)
    _got3, _, _ = resolve_context("上海呢", ["河南呢", "河北呢", "北京采用哪一种选科模式"])
    check("三级追问链：上海呢 仍能还原", _got3 == "上海采用哪一种选科模式", _got3)

    # 上文本身零主题时不假装改动（旧实现返回 changed=True 但结果零信息）
    check("上文零主题时不假装改动", resolve_query("河南呢", "河北呢") == ("河南呢", False))

    # 路由吃还原词：河南呢 单独路由会落 general，还原后应落 admission
    from layers.dispatch import route_agent as _route
    import json as _json, os as _os
    _root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    _cfg = _json.loads(open(_os.path.join(_root, "config.example.json"), encoding="utf-8").read())
    _a_raw, _, _ = _route("河南呢", _cfg, ask_round=0)
    check("说明：零主题短问句单独路由拿不到领域信号（这正是要还原的原因）",
          _a_raw["id"] in ("general", "admission"), _a_raw["id"])

    print("")
    print("ADR-0067 意图前置 + 本地够答不联网")
    print("")

    import server as _srv67

    # ADR-0069：本地够不够用由模型判（pick.province_ok），不是数段数的代码规则
    check("代码里不再有「数段数判够用」的常量",
          not hasattr(_srv67, "LOCAL_ENOUGH_N"))
    check("意图前置守卫可调用（异常不外抛）",
          callable(_srv67._intent_guard))

    # ADR-0099 阶段三：实体缺口误抽回归。旧正则从「高三体检结果对专业选择影响大吗」
    # 抓出「三体检结果对专业」并拼「选考科目要求」，把体检题搜成选科题。
    check("实体抽取：体检结果对专业选择影响 → 不误抽专业",
          _srv67._entity_gap("高三体检结果对专业选择影响大吗？", []) == [],
          _srv67._entity_gap("高三体检结果对专业选择影响大吗？", []))
    check("实体抽取：临床医学专业仍认",
          _srv67._entity_gap("读临床医学专业", []) == ["临床医学专业"],
          _srv67._entity_gap("读临床医学专业", []))
    check("实体抽取：人工智能专业仍认",
          _srv67._entity_gap("人工智能专业", []) == ["人工智能专业"],
          _srv67._entity_gap("人工智能专业", []))
    check("实体抽取：对外汉语专业仍认（只拒结尾「对」，不拒开头）",
          _srv67._entity_gap("对外汉语专业", []) == ["对外汉语专业"],
          _srv67._entity_gap("对外汉语专业", []))

    # 意图判定必须在检索之前（源码顺序）
    _src67 = __import__("inspect").getsource(_srv67.Handler.do_POST)
    _seg67 = _src67[_src67.index('path == "/api/prepare"'):]
    _i_intent = _seg67.find("_intent_guard(")
    _i_rag = _seg67.find("rag_search(")
    _i_web = _seg67.find("websearch.search(")
    check("意图判定在检索之前（ADR-0067 核心）", 0 < _i_intent < _i_rag,
          "intent@%d rag@%d" % (_i_intent, _i_rag))
    check("意图判定在联网之前", 0 < _i_intent < _i_web,
          "intent@%d web@%d" % (_i_intent, _i_web))

    # 本地够答闸门：W-06 分支存在，且联网查询用还原词
    check("省籍判定读模型给的 province_ok（不数段数）",
          "province_ok" in _seg67, "")
    check("省籍不匹配时仍会联网", "province-gap" in _seg67)
    check("省份联网查询用还原后的词（不再丢原问题）",
          "web_query = question" not in _seg67)

    # ADR-0069 补漏（2026-12-08 广东复测）：规则 6 原来写「全国通用规则=true」，
    # 挑到的 8 段全是通用讲解时模型按字面判 true，W-06 把联网挡住 → 广东零官方
    # 链接。收紧后：问某省时只有通用讲解一律 false，true 必须有该省官方依据。
    import layers.rag as _rag69
    _pp = getattr(_rag69, "PICK_PROMPT", "")
    check("province_ok=true 口径=有该省官方政策文件（不是通用讲解）",
          "该省自己的官方政策文件" in _pp)
    check("province_ok=false 覆盖「只有通用讲解」的情形",
          "只有全国通用讲解" in _pp and "不算" in _pp)

    print("")
    print("ADR-0071 同义措辞同链路（变体闸门 + 换省追问 + 省籍闸门）")
    print("")

    from core.websearch import is_short_followup as _isf, resolve_query as _rq
    from layers.intake.intent import variant_hit as _vh, pick_variant as _pv

    _l4 = next(t for t in _cfg["intent"]["types"] if t["id"] == "L4")
    # 2026-12-08 实测：「广东呢，采用什么模式」9 字被判成新问题，上下文全丢。
    check("换省追问：「广东呢，采用什么模式」判为需还原",
          _isf("广东呢，采用什么模式", _cfg))
    check("不误判：自带主题的「广东高考呢」", not _isf("广东高考呢", _cfg))
    check("不误判：完整问句「广东采用哪一种选科模式」",
          not _isf("广东采用哪一种选科模式", _cfg))
    _r71, _c71 = _rq("广东呢，采用什么模式", "河北采用哪一种选科模式")
    check("换省还原：产出「广东采用哪一种选科模式」",
          _r71 == "广东采用哪一种选科模式" and _c71, _r71)
    # 变体：「采用什么」里藏着「用什么」，以前直接换资源推荐骨架。
    check("变体拦截：「采用什么模式」不换资源推荐骨架",
          _vh(_l4, "广东呢，采用什么模式", _cfg) is None)
    check("变体拦截：pick_variant 仍用主骨架",
          "资源推荐" not in str(_pv(_l4, _vh(_l4, "广东呢，采用什么模式", _cfg))["name"]))
    check("变体保留：「用什么教材」仍触发", _vh(_l4, "用什么教材", _cfg) == "用什么")
    check("变体保留：「推荐什么资料」仍触发",
          _vh(_l4, "推荐什么资料", _cfg) is not None)
    check("变体保留：无歧义短语「有什么推荐」仍触发",
          _vh(_l4, "有什么推荐", _cfg) == "有什么推荐")
    # 两字简称归一（ADR-0071 补）：只归一全称，单字继续不收。
    from core.child import explicit_province as _ep
    check("简称：「内蒙」归一成内蒙古", _ep("内蒙采用什么模式") == ["内蒙古"])
    check("简称：单字仍不收（苏教版教材不误判）", _ep("苏教版数学怎么学") == [])
    check("简称追问：「内蒙呢，采用什么模式」判为需还原",
          _isf("内蒙呢，采用什么模式", _cfg))
    _r72, _c72 = _rq("内蒙呢，采用什么模式", "山东采用哪一种选科模式")
    check("简称还原：产出「内蒙古采用哪一种选科模式」",
          _r72 == "内蒙古采用哪一种选科模式" and _c72, _r72)
    # ADR-0071：省级官方域表 + 挂链归属闸门（2026-12-08 上海题挂出北京文件）
    from core import websearch as _ws
    check("省域表：上海 → shmeea.edu.cn（上海区级域已补，仍含考试院主域）",
          "shmeea.edu.cn" in _ws.official_domains_for(["上海"])
          and any(".shanghai.gov.cn" in d for d in _ws.official_domains_for(["上海"])))
    check("省域表：港澳台不在表内（无内地选科）",
          _ws.official_domains_for(["香港", "澳门", "台湾"]) == [])
    check("归属：beijing.gov.cn 不算上海",
          not _ws.domain_in_province("www.beijing.gov.cn", ["上海"]))
    check("归属：beijing.gov.cn 算北京",
          _ws.domain_in_province("www.beijing.gov.cn", ["北京"]))
    check("国家层面：www.gov.cn 是、beijing.gov.cn 不是",
          _ws.is_national_domain("www.gov.cn")
          and not _ws.is_national_domain("www.beijing.gov.cn"))
    check("挂链闸门：上海题不挂北京文件（京教计标题无省名也不放行）",
          _srv67.append_official_links(
              "看[1]", [{"id": 1, "links": [
                  {"url": "https://www.beijing.gov.cn/a.html", "no": "京教计〔2018〕21号"}]}],
              "上海呢") == "")
    check("挂链闸门：国家层面照挂",
          "国发〔2014〕35号" in _srv67.append_official_links(
              "看[1]", [{"id": 1, "links": [
                  {"url": "http://www.gov.cn/gongbao/x.htm", "no": "国发〔2014〕35号"}]}],
              "上海呢"))
    check("挂链闸门：本省官方域照挂",
          "沪教委基〔2020〕1号" in _srv67.append_official_links(
              "看[1]", [{"id": 1, "links": [
                  {"url": "https://www.shmeea.edu.cn/x.html", "no": "沪教委基〔2020〕1号"}]}],
              "上海呢"))

    # 省籍闸门：province_ok 单项不够，必须「可答=full」才允许不联网。
    check("省籍闸门：省籍=是且可答=full 才不联网",
          _srv67.province_gap_needs_web(
              {"province_ok": True, "answerable": "full"}, _cfg) is False)
    check("省籍闸门：通用讲解（partial）仍联网",
          _srv67.province_gap_needs_web(
              {"province_ok": True, "answerable": "partial"}, _cfg) is True)
    check("省籍闸门：省籍不匹配/无信号一律联网",
          _srv67.province_gap_needs_web({"province_ok": False}, _cfg)
          and _srv67.province_gap_needs_web({}, _cfg))

    print("")
    print("声明口径：零引用不得自称「检索资料生成」（2026-12-10 语料 2.5 实测）")
    print("")

    # 学科方法/教养类题本地无对口语料，模型纯通识作答（refs=0），此前却印
    # 「AI 检索资料生成」——拿通识冒充有据。零引用必须如实说通识。
    _ev_decl = [{"id": 1, "title": "选科政策", "content": "2027 版要求", "src": ""}]
    _z = refcheck.number_correction(
        "x", {"untraceable": ["30"], "refs": 0}, _ev_decl)
    check("零引用 → 声明改为通识分析", "通识分析" in _z and "检索资料生成" not in _z, _z)
    _y = refcheck.number_correction(
        "x", {"untraceable": ["30"], "refs": 5}, _ev_decl)
    check("有引用 → 声明参考本地资料", "参考本地资料与公开信息生成" in _y, _y)
    # 问诊流入口：number_check 的返回值没有 refs，靠 answer 现数
    _w = refcheck.number_correction(
        "x", {"untraceable": ["30"], "answer": "物理刷题不提分，先归因错题。"}, _ev_decl)
    check("问诊流无 refs 字段时按正文数（零引用→通识）", "通识分析" in _w, _w)
    _v = refcheck.number_correction(
        "x", {"untraceable": ["30"], "answer": "覆盖率 95% [1]。"}, _ev_decl)
    check("问诊流正文有引用 → 声明参考本地资料", "参考本地资料与公开信息生成" in _v, _v)
    _u = refcheck.number_correction("x", {"untraceable": []}, _ev_decl)
    check("无查无出处数字 → 不加任何声明", _u == "", _u)

    print("")
    print("ADR 编号一致性（改号漏网三连后按定律五补的离线断言，2026-12-17）")
    print("")

    # 0082→0089 漏两处、清零后 0081→0091 又漏 websearch.py:581——同一型漏网连踩
    # 三次，靠人眼 grep 已不可靠，把编号/引用一致性写成断言，改一次跑一次。
    import re as _re

    _by_no = {}
    for _fn in os.listdir(os.path.join(_root, "docs", "adr")):
        _m = _re.match(r"(\d{4})-", _fn)
        if _m:
            _by_no.setdefault(_m.group(1), []).append(_fn)
    # 豁免两张历史撞号：0023 已在 AGENTS.md 登记；0037（云端运维底座 vs
    # 库隔离锚点，2026-12-17 新发现）待裁决，裁决改号后从豁免表移除。
    _dup = {k: v for k, v in _by_no.items()
            if len(v) > 1 and k not in ("0023", "0037")}
    check("编号唯一：docs/adr/ 无未登记撞号（豁免 0023/0037）", not _dup, str(_dup))

    # 引用存在：全仓 ADR-XXXX 必须指向存在的编号文件。豁免 0066/0068——
    # AGENTS.md 尾部清单里有决策记录，但 docs/adr/ 一直缺文件（待补文或改引）。
    _miss_ok = ("0066", "0068")
    _skip = {".git", ".scratch", ".venv", "__pycache__",
             "test_results", ".qc_tmp", "logs", "node_modules"}
    _pat = _re.compile(r"ADR-(\d{4})")
    _missing = {}
    for _dp, _dns, _fns in os.walk(_root):
        _dns[:] = [d for d in _dns if d not in _skip]
        for _fn in _fns:
            try:
                _txt = open(os.path.join(_dp, _fn), encoding="utf-8",
                            errors="ignore").read()
            except OSError:
                continue
            for _no in set(_pat.findall(_txt)):
                if _no not in _by_no and _no not in _miss_ok:
                    _missing.setdefault(_no, []).append(
                        os.path.relpath(os.path.join(_dp, _fn), _root))
    check("引用存在：ADR-XXXX 全部指向存在的编号文件（豁免 0066/0068）",
          not _missing, str(_missing)[:160])

    print("")
    if FAIL:
        print("未通过 %d 项：%s" % (len(FAIL), "、".join(FAIL)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
