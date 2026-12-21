# -*- coding: utf-8 -*-
"""联网检索适配器（lan-share 票07）：Tavily / Serper 适配（2026-12-15 加 Serper）。

联网范围与次数全部在编排层控制（server.py prepare 在 E-05 none / V-03
blocked 时才调用），不作为模型的自由工具——触发条件是机器可判定的缺口，
不给模型「觉得资料不准就绕过」的自由裁量（2026-11-23 拍板，见 07 票）。

来源分三档（2026-11-24 修订）：official（官方）/ unofficial（已知非官方
平台）/ unknown（未标注）。判定只做域名规则的「相等或真子域」匹配，不做
证书、备案、页面自证——它是提示词采信口径的依据，不是安全边界。

失败/超时返回空列表，由调用方按原「无资料」路径显式降级（W-02）——
联网是补充层，绝不阻塞主链路。纯标准库。
"""
import email.utils
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import qclog
from core.config import DATA

LOG = qclog.get("app")

# 默认官方域：命中即标「网络来源（官方）」，提示词里官方优先采信。
# 规则语义统一为「相等或子域」——gov.cn 覆盖 *.gov.cn，不需要写星号。
DEFAULT_OFFICIAL = ("gov.cn", "bjeea.cn", "moe.gov.cn")

# 已知非官方平台：内容平台/UGC 只作线索，不当政策依据或数字出处。
# 不列培训机构——它们可能是合法信息源，只是不该给政策背书，归 unknown。
DEFAULT_UNOFFICIAL = ("zhihu.com", "baike.baidu.com", "baijiahao.baidu.com",
                      "sohu.com", "163.com", "sina.com.cn", "weibo.com",
                      "xiaohongshu.com", "douyin.com", "bilibili.com",
                      "toutiao.com")

# 单条联网正文上限：本地证据有 clip_sentence(1200)，联网结果没理由更长；
# 不裁的话 max_results 条 × 每条约 2k 字符会直接把提示词撑大。
_CONTENT_CLIP = 1200

# 排序档位（ADR-0089）：official 永远在前，同档内按发布日期取新。
_TIER_RANK = {"official": 0, "unknown": 1, "unofficial": 2}

# 学段无关词表（ADR-0052 详细规划链）：目标学段是 key 时，正文/标题出现 value
# 中的词 = 别的学段的内容，丢弃。实测起因：「三年级寒假学习计划」检索命中
# yjbys.com，正文是「每天做中考数学最后一题、两天做一题物理竞赛、化学竞赛」
# ——三年级的孩子配中考内容。宁可少一条，不要错一条。
# 各学段保留自己学段的标志性词：小学目标不丢「小升初」（衔接话题），
# 初中目标不丢「中考」，高中目标不丢「高考」。
#
# ADR-0053 边界修补：原来三张表手写，漏得很厉害——小学目标放行「七年级/初一/高一」，
# 初中目标放行「高一」。改成按学段表生成，一种写法都不漏；七年级 与 初一 两套写法
# 同时进表（学校普遍写七年级）。
_SPAN_GRADES = {
    "小学": ("一年级", "二年级", "三年级", "四年级", "五年级", "六年级",
             "1年级", "2年级", "3年级", "4年级", "5年级", "6年级"),
    "初中": ("初一", "初二", "初三", "七年级", "八年级", "九年级",
             "初中", "初中一年级", "初中二年级", "初中三年级"),
    "高中": ("高一", "高二", "高三", "高中", "高中一年级", "高中二年级", "高中三年级"),
}
_SPAN_MARKS = {
    "小学": ("中考", "高考", "物理竞赛", "化学竞赛", "必修", "选修", "大学", "考研",
             "一模", "二模", "自主招生", "强基计划"),
    "初中": ("高考", "物理竞赛", "化学竞赛", "必修", "选修", "大学", "考研"),
    "高中": ("幼儿园", "小学", "拼音", "识字", "小升初", "中考"),
}
_SPAN_ALIEN = {}
for _span, _marks in _SPAN_MARKS.items():
    _alien = list(_marks)
    for _other, _grades in _SPAN_GRADES.items():
        if _other != _span:
            _alien.extend(_grades)
    _SPAN_ALIEN[_span] = tuple(_alien)


def filter_by_span(items, span, rid="-"):
    """按目标学段丢弃学段不符的联网条目（ADR-0052）。

    items 是 search() 的返回；span 是 question_span 给的目标学段。
    未知学段（空串/幼儿园）原样放行——过滤只治「明显是别的学段」。
    """
    alien = _SPAN_ALIEN.get(span) or ()
    if not alien or not items:
        return items or []
    out = []
    for it in items:
        hay = "%s %s" % (str(it.get("title") or ""), str(it.get("content") or ""))
        # 「3 个月」「六个月」讲的是月龄/时长，不是三年级：不问清楚就按三年级搜，
        # 检回的必然是错龄内容，只能退回通用话术。这类查询直接不放行。
        if re.search(r"[0-9一二三四五六七八九十两几]\s*个月", hay):
            LOG.warning("[%s] W-03 学段不符丢弃 | %s | 目标=%s | 命中词=月龄",
                        rid, it.get("domain"), span)
            continue
        hit = next((w for w in alien if w in hay), None)
        if hit:
            LOG.warning("[%s] W-03 学段不符丢弃 | %s | 目标=%s | 命中词=%s",
                        rid, it.get("domain"), span, hit)
            continue
        out.append(it)
    return out


# 全档年级词（ADR-0053 年级定向）：判断联网条目讲的是不是目标年级。
# 「七年级」与「初一」同档归并，其余按原词比较（列举取并集，命中任一即算）。
_GRADE_TOKENS = ("幼儿园", "一年级", "二年级", "三年级", "四年级", "五年级", "六年级",
                 "初一", "初二", "初三", "七年级", "八年级", "九年级",
                 "高一", "高二", "高三")
_GRADE_ALIAS = {"七年级": "初一", "八年级": "初二", "九年级": "初三",
                "初中一年级": "初一", "初中二年级": "初二", "初中三年级": "初三",
                "高中一年级": "高一", "高中二年级": "高二", "高中三年级": "高三"}

# 场景词：原问题里带了场景就并进规划查询（实测「寒假」并入后召回质量明显不同）。
_SCENE_WORDS = ("寒假", "暑假", "周末", "期中", "期末", "开学", "国庆", "五一")

# 学科内的具体板块（ADR-0053 第三味药）：家长说的往往是「文言文老丢分」「作文写不好」
# 这种具体问题，不只是「语文怎么规划」。原问题点到哪个板块就把哪个板块并进查询——
# 否则检回来的全是通用作息表，答不出「这个毛病用什么知识点治」。
_ASPECTS = ("文言文", "古诗文", "古诗词", "默写", "作文", "写作", "阅读理解",
            "现代文", "名著", "整本书", "字音字形", "病句", "成语",
            "函数", "几何", "代数", "计算", "应用题", "压轴题",
            "听力", "语法", "单词", "完形", "听说",
            "物理", "化学", "生物", "政治", "历史", "地理")

# 板块 → 学科：家长说「文言文丢分」时原话里没有「语文」二字，查询不能因此丢掉学科
_ASPECT_OF_CHINESE = ("文言文", "古诗文", "古诗词", "默写", "作文", "写作", "阅读理解",
                      "现代文", "名著", "整本书", "字音字形", "病句", "成语")
_ASPECT_SUBJ = {
    "语文": _ASPECT_OF_CHINESE,
    "数学": ("函数", "几何", "代数", "计算", "应用题", "压轴题"),
    "英语": ("听力", "语法", "单词", "完形", "听说"),
}


def _aspect_of(ref):
    """原问题点到的学科板块（没有返回空串，只取第一个——多板块会让查询发散）。"""
    return next((a for a in _ASPECTS if a in (ref or "")), "")


# 追问轮补主语用的主题词（ADR-0063）。家长追问只会说「河北呢」「那浙江呢」
# 「这个怎么算」，查询里没有任何主题——实测量子（2026-12-08 14:13）：
# 「河北呢」联网搜到的是「河北省第四次全国农业普查」「河北大学新闻」，
# 角标 [4][5] 全挂在无关内容上。所以短追问必须从上文借主语。
_POLICY_TOPICS = ("选科", "选考", "高考", "赋分", "等级考", "合格考", "招生",
                  "志愿", "录取", "分数线", "批次", "强基", "综合评价")
# 幼小初升学主题词（2026-12-18 升学政策入口）：**只供 followup_query 抽上文主题**，
# 不进 is_short_followup 的判据——「那材料呢」本身零主题，要当追问还原；
# 若把这些词并进 _POLICY_TOPICS，它会被判成「自带主题」不再还原，检索反而空。
_XUESHENG_TOPICS = ("幼升小", "小升初", "中考", "中招", "入学", "派位", "学区",
                    "划片", "报名", "材料", "审核", "学位", "转学", "非京籍",
                    "京籍", "集体户", "信息采集", "划片入学", "登记入学",
                    "社保", "断缴", "补救")
# 北京区级名（与 server._DISTRICT_ALIASES 同源；本模块不反向依赖 server，
# 本地列一份。只用于追问还原时补区名，不参与省份判定）。
BEIJING_DISTRICTS = ("东城", "西城", "朝阳", "丰台", "石景山", "海淀", "门头沟",
                     "房山", "通州", "顺义", "昌平", "大兴", "怀柔", "平谷",
                     "密云", "延庆", "燕山", "经开")
# 政策题分层判据（2026-12-10，ADR-0073 补四收口）：_POLICY_TOPICS 里的词按
# 「是否自带政策对象」分两档。两处消费：server._policy_need（判政策题）与
# 本模块 _topic_terms（联网结果逐条核主题，ADR-0091）——前者整表参与追问
# 判定/借主语，后者强词命中即只取强词，口径见各自函数注释（定律一）。
#   强词：本身就是政策对象（赋分/录取…），单命中即政策题；
#   话题词：只是领域背景（选科/高考/报考），「选科时特别纠结怎么办」问的是
#   方法/心理不是政策——需与下面的对象词共现才算政策查询意图（定律二：
#   看信息量不看字面量）。
_POLICY_TOPIC_STRONG = ("赋分", "等级考", "合格考", "招生", "志愿",
                        "录取", "分数线", "批次", "强基", "综合评价")
_POLICY_TOPIC_SOFT = ("选科", "选考", "高考", "报考")
# 升学政策入口（2026-12-18）：幼小初升学政策题的判据。强词单命中即政策题；
# 软词（入学/报名/材料/审核）必须与 _POLICY_OBJECT_WORDS 共现才算——
# 「孩子刚入学不适应」「材料买什么」是习惯/生活题，不能因泛词就联网。
_POLICY_STRONG_XUESHENG = ("幼升小", "小升初", "中考", "中招", "派位", "划片",
                           "学区", "登记入学", "多校划片", "单校划片", "校额到校",
                           "公民同招", "非京籍", "集体户", "无房家庭",
                           "社保", "断缴", "补救")
_POLICY_SOFT_XUESHENG = ("入学", "报名", "材料", "审核", "学位", "转学", "信息采集")
_POLICY_OBJECT_WORDS = ("政策", "规定", "要求", "文件", "办法", "通知", "方案",
                        "时间", "流程", "条件", "限制", "门槛", "资格", "规则",
                        "改革", "变化", "模式", "制度", "标准", "能报", "不能报")
# 学科名与年级：自带这些词的问句已经说清「问什么」，不是纯指代追问。
# 实测踩坑：「小学三四年级语文怎么规划」12 字，长度阈值放 12 就被误判成追问，
# 于是给它拼了上文的「选科」，查询被污染。
_SUBJECT_WORDS = ("语文", "数学", "英语", "物理", "化学", "生物", "政治", "历史",
                  "地理", "科学", "道法", "作文", "阅读")
_GRADE_WORDS = ("幼儿", "小学", "初中", "高中", "一年级", "二年级", "三年级", "四年级",
                "五年级", "六年级", "初一", "初二", "初三", "高一", "高二", "高三",
                "七年级", "八年级", "九年级")
_FOLLOWUP_MAX_LEN = 8           # 「河北呢」「那浙江呢」「这个怎么算」都 ≤6；再长就有主语了
# 承接词（ADR-0071）：「广东呢，采用什么模式」9 字，超过字数阈值，但语义上仍然
# 只给了省名 + 一个指向他的承接词，主题留在上文里。带省名 + 承接词 + 零主题
# 就是换省追问，不能因为句子长了两个字就当成新问题。
_BRIDGE_WORDS = ("呢", "那", "那么", "这个", "同样", "也是", "换成", "换")


def _followup_bridge_on(cfg):
    """换省追问识别开关（web_search.followup_bridge，缺省开）——ADR-0071 回退用。"""
    if not cfg:
        return True
    return bool(((cfg.get("web_search") or {}).get("followup_bridge", True)))


def is_short_followup(question, cfg=None):
    """是不是「只有指代、没有主题」的追问（ADR-0063 / ADR-0071）。

    判据一（换省/指代追问）：含省名 + 承接词 + 不含主题词/学科/年级。
    「广东呢，采用什么模式」算——主题「选科」在上文，这句只换了省。
    判据二（原口径）：去标点后 ≤8 字，且不含主题词、学科名、年级。
    「河北呢」「那浙江呢」「这个怎么算」算；
    「河北选科怎么选」「小学三四年级语文怎么规划」不算（自带主题，原样检索）。
    """
    q = re.sub(r"[\s，。？！?!、,.]+", "", str(question or ""))
    if not q:
        return False
    if (_followup_bridge_on(cfg) and _provinces_in(q)
            and any(w in q for w in _BRIDGE_WORDS)):
        # 2026-12-08 实测：不还原时「广东呢，采用什么模式」以残缺问句进检索，
        # 判型换错骨架、政策分级落到 GENERAL、时效校验被跳过，联网检到的
        # 官方条目一条没被引用，末尾只剩一条通用链接。
        if not any(t in q for t in _POLICY_TOPICS) \
                and not any(w in q for w in _SUBJECT_WORDS) \
                and not any(w in q for w in _GRADE_WORDS) \
                and not _aspect_of(q):
            return True
    if len(q) > _FOLLOWUP_MAX_LEN:
        return False
    if any(t in q for t in _POLICY_TOPICS):
        return False
    if any(w in q for w in _SUBJECT_WORDS):
        return False
    if any(w in q for w in _GRADE_WORDS):
        return False
    if _aspect_of(q):
        return False
    return True


def resolve_query(question, prev_question):
    """把短追问还原成一个完整可检索的问句（ADR-0064 / 0065）。

    这是**上下文理解**，不是检索技巧：家长说「河北呢」，人理解成「河北采用哪种
    选科模式」——检索就该拿这句完整意思去查，和是否首轮无关。

    prev_question 可以是**多级追问链**上的任一上句；调用方应传入最近若干条用户
    发言（服务端按「最近一条带主题的」挑），因为「北京… → 河北呢 → 河南呢」里
    紧邻的上文「河北呢」本身也没有主题。

    规则（按优先级）：
      ① 上文自带主题 + 当前追问含省份 + 上文单省 → 省份替换
         「河南呢」+「北京采用哪一种选科模式」→「河南采用哪一种选科模式」
      ② 上文自带主题但没有省份可换 → 抽上文主题词拼上
      ③ 上文也是短追问（零主题）→ 无法还原，原样返回

    返回 (查询, 是否真的补到了信息)。
    """
    q = str(question or "").strip()
    prev = str(prev_question or "").strip()
    if not q or not is_short_followup(q):
        return q, False
    # 上文本身也是零主题追问：还原不出东西，别假装改动（ADR-0065 实测：
    # 「河南呢」+「河北呢」曾返回改动=True 但结果还是「河南呢」）。
    if not prev or is_short_followup(prev):
        return q, False

    cur_provs = _provinces_in(q)
    prev_provs = _provinces_in(prev)
    if cur_provs and len(prev_provs) == 1:
        # ① 省份替换：把上文里那**一个**省名换成当前省的。
        # 只在上文单省时用替换——上文是「北京和上海哪个是3+3」这种双省对比时，
        # 替换会把两个省都变成当前省（「广东和广东哪个是3+3」），语义全错，
        # 那种情况退回主题词拼接。
        out = prev.replace(prev_provs[0], cur_provs[0])
        return out[:60], out != prev

    # ② 没有省份可换：抽上文主题词补上
    rewritten = followup_query(q, prev)
    return rewritten, rewritten != q


def resolve_context(question, prev_questions, cfg=None):
    """从最近若干条用户发言里挑一条带主题的，做追问还原（ADR-0065）。

    prev_questions 是**从新到旧**排列的用户发言列表（前端 `prevQuestionChain`）。
    多级追问链「北京… → 河北呢 → 河南呢」里，紧邻的上文「河北呢」零主题，
    必须往回跳到「北京采用哪一种选科模式」才拿得到主语。

    返回 (查询, 用到的上文, 是否改动)。
    """
    q = str(question or "").strip()
    if not is_short_followup(q, cfg):
        return q, "", False
    for prev in (prev_questions or []):
        prev = str(prev or "").strip()
        if not prev or prev == q or is_short_followup(prev, cfg):
            continue
        resolved, changed = resolve_query(q, prev)
        if changed:
            return resolved, prev, True
    return q, "", False


# 省级区划名（与 core.child.PROVINCE_SEQ 同源）。这里本地再列一份是为了
# websearch 不反向依赖 child 模块（child 已被 server 导入，反向 import 会成环）。
PROVINCE_SEQ = ("北京", "上海", "天津", "重庆", "河北", "山西", "辽宁", "吉林",
                   "黑龙江", "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南",
                   "湖北", "湖南", "广东", "海南", "四川", "贵州", "云南", "陕西",
                   "甘肃", "青海", "内蒙古", "广西", "西藏", "宁夏", "新疆",
                   "台湾", "香港", "澳门")


# 两字以上口语简称（与 core.child.PROVINCE_ALIAS 同源；本模块不反向依赖 child，
# PROVINCE_SEQ 同理）。单字简称不收：「苏教版/鲁教版/沪教版」会误伤。
PROVINCE_ALIAS = {"内蒙": "内蒙古"}


def _provinces_in(text):
    t = str(text or "")
    for alias, full in PROVINCE_ALIAS.items():
        if alias in t:
            t = t + " " + full
    return [p for p in PROVINCE_SEQ if p in t]


# 省级官方域表（data/province_official.json，人工核过，随项目提交）。
# 2026-12-08 实测：问「上海呢」时官方域只配了 gov.cn/bjeea/moe/edu.cn，结果
# 4 条「官方」全是武汉学院、西南大学研究中心、郑州大学、中国教育在线——
# edu.cn 整域算官方把院校站和媒体站都放进来了；而上海考试院 shmeea.edu.cn
# 不在表里，定向查询也落不到。所以问某省时只在该省域里搜，挂链也只认该省域
# 或国家层面。港澳台不在表内：没有内地这套选科，按「无官方源」处理。
_PROV_OFFICIAL_FILE = os.path.join(DATA, "province_official.json")
_PROV_CACHE = {"mtime": None, "map": {}}

# 国家层面：国务院门户与教育部（含子域）+ 阳光高考平台。省级 xx.gov.cn 不算 ——
# 「京教计」这种发在 beijing.gov.cn 的地方文件，问上海时必须被挂链闸门挡住。
# yz.chsi.com.cn（阳光高考，2026-12-10 放开）：教育部学生服务与素质发展中心运营的
# 高校招生阳光工程指定平台，《教学〔2003〕3号》等全国性招生文件原文挂在上面；
# 只放行 yz. 子域，chsi.com.cn 整域（学历查询等业务）不跟进——精确进表，不整域宽松。
NATIONAL_HOSTS = ("gov.cn", "www.gov.cn", "moe.gov.cn", "yz.chsi.com.cn")


def is_national_domain(host):
    """只认国务院门户、教育部与阳光高考平台；省级 gov.cn（beijing.gov.cn 等）不算国家层面。"""
    host = str(host or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in NATIONAL_HOSTS:
        return True
    return host.endswith(".moe.gov.cn")


def province_official_map():
    """省 → {"domains": [...], "aliases": [...]}；文件缺失/损坏返回空表。"""
    try:
        st = os.stat(_PROV_OFFICIAL_FILE)
    except OSError:
        return {}
    if _PROV_CACHE["mtime"] == st.st_mtime:
        return _PROV_CACHE["map"]
    try:
        with open(_PROV_OFFICIAL_FILE, encoding="utf-8") as f:
            data = json.load(f)
        got = data if isinstance(data, dict) else {}
    except Exception as exc:
        LOG.warning("[W-06] 省级官方域表读取失败：%s: %s", type(exc).__name__, str(exc)[:120])
        got = {}
    _PROV_CACHE["mtime"] = st.st_mtime
    _PROV_CACHE["map"] = got
    return got


def official_domains_for(provinces):
    """点名省份的官方域（去重、保序）；没有配置返回空。"""
    table = province_official_map()
    out = []
    for p in provinces or []:
        row = table.get(p)
        for d in (row or {}).get("domains") or []:
            d = _norm_rule(d)
            if d and d not in out:
                out.append(d)
    return out


def domain_in_province(host, provinces):
    """这个域名能不能归到点名的省：命中该省官方域，或主机里带该省拼音。"""
    host = str(host or "").strip().lower().rstrip(".")
    if not host:
        return False
    table = province_official_map()
    for p in provinces or []:
        row = table.get(p) or {}
        for d in row.get("domains") or []:
            if _match(host, d):
                return True
        for a in row.get("aliases") or []:
            # 域后缀/标签匹配（2026-12-18 评审，P2）：不再用子串放行，
            # 否则 beijing.evil.com / shanghai-news.com 这类仿冒域会被当成官方。
            a = str(a or "").strip().lower()
            if a and (host == a or host.endswith("." + a)
                      or ("." + a + ".") in host):
                return True
    return False


def followup_query(question, prev_question):
    """短追问补上文主语，拼成可检索的查询（ADR-0063）。

    「河北呢」+ 上文「北京采用哪一种选科模式」→「河北呢 选科 高考 模式」。
    做法是**抽上文里的主题词**再拼，不是整句拼接——整句会把「北京」带进去，
    搜出来还是北京的资料（本次真凶之一）。取不到主题就原样返回，不瞎拼。
    """
    q = str(question or "").strip()
    prev = str(prev_question or "")
    if not is_short_followup(q) or not prev:
        return q
    # 剥离承接词（2026-12-18 评审，P2）：「那西城呢」「那材料呢」里的「那…呢」
    # 是口语承接，不是检索主题；留在查询里会稀释主题词、污染联网定向。
    q = re.sub(r"^(那|那么|这个|同样|也是|换成|换)", "", q).strip()
    q = re.sub(r"(呢|吗|吧|啊)$", "", q).strip()
    topics = [t for t in _POLICY_TOPICS if t in prev]
    if not topics:
        # 升学政策入口（2026-12-18）：「那材料呢」+「东城区幼升小怎么报名」里，
        # 主题词全是幼小初词，_POLICY_TOPICS 一个都不中 → 不还原 → 检索零命中。
        topics = [t for t in _XUESHENG_TOPICS if t in prev]
    if not topics:
        asp = _aspect_of(prev)
        if asp:
            topics = [asp]
    if not topics:
        return q
    # 去重且最多三个主题词，太多会把查询稀释。
    # 2026-12-18 评审（P2）去重加子串包含判断：非京籍/京籍、入学/登记入学
    # 这类包含关系会互挤配额，先按长词优先、短词若已被包含则丢弃。
    seen, picked = set(), []
    for t in sorted(topics, key=len, reverse=True):
        if any(t in s or s in t for s in seen):
            continue
        seen.add(t)
        picked.append(t)
    # 升学政策入口（2026-12-18）：追问不带区名时把上文点到的区补进查询，
    # 「那材料呢」→「那材料呢 东城 幼升小 报名 材料」，检索才召回该区细则；
    # 当前追问自带区名（「那西城呢」）时以它为准，不拼上文区。
    d_hit = ""
    if not any(d in q for d in BEIJING_DISTRICTS):
        d_hit = next((d for d in BEIJING_DISTRICTS if d in prev), "")
    parts = ([d_hit] if d_hit else []) + picked[:3]
    return "%s %s" % (q, " ".join(parts))


def _subject_of(ref):
    """学科：先认原话里的学科名，认不出用板块反推（文言文→语文）。"""
    subj = next((s for s in ("语文", "数学", "英语", "外语") if s in (ref or "")), "")
    if subj:
        return subj
    asp = _aspect_of(ref)
    for k, words in _ASPECT_SUBJ.items():
        if asp in words:
            return k
    return ""


def _grade_hits(hay):
    """条目里出现了哪些年级词（归并后）。"""
    out = set()
    for t in _GRADE_TOKENS:
        if t in hay:
            out.add(_GRADE_ALIAS.get(t, t))
    return out


def prefer_target_grade(items, grades, rid="-"):
    """把命中目标年级的条目排到最前（ADR-0053），只排序不丢弃。

    实测两轮检索混回来的条目里一半是「高一寒假学习计划通用12篇」这种别的
    年级或无年级的通用模板，家长要的是「高二怎么安排」。分三档：
    命中目标年级 = 0（对症）、没提任何年级 = 1（通用）、只提了别的年级 = 2
    （错年级）。档内保持 Tavily 原顺序。不硬丢是因为可能唯一几条可用的
    都是「高中寒假怎么学」这种覆盖型/无年级文章，丢了就空手。
    """
    want = set()
    for g in grades or []:
        g = str(g or "").strip()
        if g:
            want.add(_GRADE_ALIAS.get(g, g))
    if not want or not items:
        return items or []
    tagged = []
    for idx, it in enumerate(items):
        hay = "%s %s" % (str(it.get("title") or ""), str(it.get("content") or ""))
        hits = _grade_hits(hay)
        rank = 0 if (hits & want) else (1 if not hits else 2)
        tagged.append((rank, idx, it))
    tagged.sort(key=lambda x: (x[0], x[1]))
    cnt = {r: sum(1 for t in tagged if t[0] == r) for r in (0, 1, 2)}
    if cnt[0] or cnt[2]:
        LOG.info("[%s] DP-05 年级定向 | 目标=%s | 对症 %d / 通用 %d / 错年级 %d（仅排序不丢）",
                 rid, "、".join(sorted(want)), cnt[0], cnt[1], cnt[2])
    return [t[2] for t in tagged]


def _target_text(grades, span):
    """目标年级串：多档写「三年级到六年级」，单档写那一档，无档退学段。"""
    if len(grades) >= 2:
        return "%s到%s" % (grades[0], grades[-1])
    if grades:
        return grades[0]
    return span


def deep_plan_queries(qspan, ref):
    """详细规划链的两轮查询（ADR-0053）：这个年级的假期规划 + 教材知识点。

    原口径（ADR-0052）只查教材目录，实测「高二寒假语文怎么规划」检回来的
    全是「必修下册必背篇目」——篇目有了，但「这个年级寒假该干什么、每天
    多少量」仍只能靠模型编通用范式。用户原话：「让模型去网络上检索这个
    年级应该怎么做寒假规划，如果没有，那就检索知识点、教材，比如提到的
    某个问题，应该要检索什么知识点、什么教材内容来解决」。两轮都发，
    结果合并后按年级定向排序（prefer_target_grade），不空手也不串档。
    原问题点到具体板块（文言文/作文/听力…）时并进查询——家长问的是那个
    毛病的治法，不是泛泛的「语文怎么学」。
    返回 (规划查询, 教材查询)。
    """
    qspan = qspan or {}
    subj = _subject_of(ref)
    aspect = _aspect_of(ref)
    # 板块已经点名了学科（文言文），就不再重复写学科词——「语文 文言文」查出来更散
    if aspect and aspect in (_ASPECT_SUBJ.get(subj) or ()):
        subj = ""
    g = _target_text(qspan.get("grades") or [], qspan.get("span") or "")
    scene = next((s for s in _SCENE_WORDS if s in (ref or "")), "")
    head = " ".join(x for x in (g, subj, aspect, scene) if x)
    plan = "%s 学习规划 每天 具体安排" % head
    return [" ".join(plan.split()), deep_plan_query(qspan, ref)]


def deep_plan_query(qspan, ref):
    """详细规划链的教材检索查询（ADR-0052/0053）：目标年级 + 学科 + 教材要素。

    qspan 是 question_span/plan_target 的返回，ref 是触发这条链的原问题
    （用来认学科与板块）。各学科的「要素词」按实测命中率定：语文=课文目录/
    必背古诗/生字（篇目级），数学/英语=知识点/目录/单词；高中语文额外带
    「必修 选择性必修」——实测「高二 语文 必修 选择性必修 必背篇目 知识点」
    首条就是部编版必修下册必背篇目整理。学科认不出时只给学段+要素，宁泛勿错。
    原问题点到具体板块（「文言文老丢分」）时用该板块替代泛学科词——用户原话
    「提到的某个问题，应该要检索什么知识点、什么教材内容来解决」。
    """
    span = (qspan or {}).get("span") or ""
    grades = (qspan or {}).get("grades") or []
    subj = _subject_of(ref)
    aspect = _aspect_of(ref)
    g = _target_text(grades, span)
    # 板块精确到知识点：数学/英语等无篇目体系的学科直接用板块当检索词，
    # 语文仍保留「必背篇目」这条主线（板块词并进去，不替换）。
    if aspect and aspect not in _ASPECT_OF_CHINESE:
        subj = aspect
        aspect = ""
    if span == "小学":
        tail = {"语文": "课文目录 必背古诗 生字",
                "数学": "知识点 目录 口算",
                "英语": "单词表 课文目录",
                "外语": "单词表 课文目录"}.get(subj, "课文目录")
        return "部编版 %s%s %s" % (g, (" " + subj) if subj else "", tail)
    if span == "高中" and subj == "语文":
        return "%s 语文%s 必修 选择性必修 必背篇目 知识点" % (
            g, (" " + aspect) if aspect else "")
    if span in ("初中", "高中"):
        base = ("%s %s" % (g, span)) if g != span else span
        return "%s%s 教材 目录 知识点" % (base, (" " + subj) if subj else "")
    return (ref or "").strip()


def web_cfg(cfg):
    """取 web_search 段；热改配置手滑写成字符串/列表时回落空表。

    config.json 每次 POST 热加载且无 schema 校验，一段写错不该让整个
    /api/prepare 500——回落空表等于「联网关闭」，主链路照常。
    """
    w = (cfg or {}).get("web_search")
    return w if isinstance(w, dict) else {}


def _provider(w):
    """联网 provider：缺省 tavily；serper 是 Google SERP 顶档（2026-12-15 加）。"""
    p = str((w or {}).get("provider") or "tavily").strip().lower()
    return p if p in ("tavily", "serper") else "tavily"


def _api_key(w):
    """按 provider 取密钥：tavily 读 api_key，serper 读 serper_api_key。

    两把 key 分开存——切换 provider 只改 provider 一个键，不丢另一家的密钥。
    """
    if _provider(w) == "serper":
        return str((w or {}).get("serper_api_key") or "").strip()
    return str((w or {}).get("api_key") or "").strip()


def enabled(cfg):
    w = web_cfg(cfg)
    return bool(w.get("enabled")) and bool(_api_key(w))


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


# 整域覆盖所有高校（含独立学院/转载站），不能作为官方域规则：edu.cn 里的
# 招生章程 PDF、外省院校转载页曾以 official 进证据（ADR-0091 河北四问；
# edu.cn 整域不算官方的口径见 ADR-0081）。
_BROAD_OFFICIAL = ("edu.cn",)


def _official_rules(w, rid="-"):
    """official_domains 删掉过宽整域规则；配置里残留 edu.cn 也一律忽略。"""
    out = []
    for d in _rules(w, "official_domains", DEFAULT_OFFICIAL):
        if d in _BROAD_OFFICIAL:
            LOG.warning("[%s] W-09 官方域规则过宽，已忽略：%s", rid, d)
            continue
        out.append(d)
    return out


def _official_for(provs, official, pdom):
    """有省份时官方域 = 国家层面 + 该省考试机构域；他省域不升格为 official。"""
    if not provs:
        return list(official)
    keep = [d for d in official if is_national_domain(d) or d in pdom]
    keep.extend(d for d in pdom if d not in keep)
    return keep


# include_domains 要的是「只搜这里」的主机，不是打档用的规则：整域规则 gov.cn
# 外发出去等于把所有省级政府站一起放进来——实测河北题检回福建教育厅问答、
# 雄安官网。所以外发时把 gov.cn 换成门户主机，打档仍用 tier_rules（ADR-0091）。
_NATIONAL_FETCH = ("www.gov.cn", "moe.gov.cn", "yz.chsi.com.cn")


def _fetch_domains(rules):
    """规则表 → include_domains：整域 gov.cn 换成国家层面精确主机（去重保序）。"""
    out = []
    for d in rules or ():
        for x in (_NATIONAL_FETCH if d == "gov.cn" else (d,)):
            if x not in out:
                out.append(x)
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


def _norm_date(raw):
    """发布日期归一成 YYYY-MM-DD。

    Tavily 返回 RFC-822（"Fri, 09 May 2025 00:00:00 GMT"），博查返回 ISO；
    直接拿原串排序等于按星期几的英文名排——旧文档会压过新问答。
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt is not None:
            return dt.strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        pass
    m = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", s)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return ""


# search_depth 降级状态（ADR-0089）：advanced 是 2 credits，部分 key/套餐直接
# 回 HTTP 432（实测 2026-12-14 全量探针 20/35 查询空手就是它造成的）。
# 第一次撞上就永久退回 basic，避免每条查询都先失败一次。
_DEPTH = {"degraded": False}


def _capacity_error(exc):
    """Tavily 的额度/容量类错误码：432/433/434。"""
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (432, 433, 434):
        return True
    return "HTTP Error 43" in str(exc)


def _exc_text(exc):
    """异常 → 可诊断的一行。HTTPError 的 str() 只有「HTTP Error 432:」，
    真正的原因在响应体里（实测 432 是「超出套餐用量上限」）——不读体，
    日志永远说不清是额度、密钥还是参数问题。"""
    head = "%s: %s" % (type(exc).__name__, str(exc)[:100])
    if isinstance(exc, urllib.error.HTTPError):
        try:
            body = exc.read().decode("utf-8", "ignore").strip()
        except Exception:
            body = ""
        if body:
            return (head + " | " + body)[:280]
    return head


def _post_json(url, body, headers, timeout):
    """POST 一个 JSON 请求，返回解析后的对象；失败抛异常给调用方按段记日志。

    抽成一层是为了让两个检索后端共用同一条「禁重定向 + 直连」通道
    （重定向会把 Authorization 头带去别的域，见 _NoRedirect），
    同时让离线验收可以只 patch 这一个出口、不碰网络。
    """
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=dict({"Content-Type": "application/json"}, **(headers or {})),
        method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _serper_query(q, include_domains):
    """Serper 是 Google SERP，没有 include_domains 参数，用 site: 语法限定：
    多域写成 (site:a OR site:b)。域名表截前 8 个，避免查询词过长。"""
    base = str(q or "").strip()[:400]
    doms = []
    for d in include_domains or []:
        d = str(d or "").strip().lstrip(".")
        if d and d not in doms:
            doms.append(d)
    if not doms:
        return base
    return "%s (%s)" % (base, " OR ".join("site:" + d for d in doms[:8]))


def _fetch(q, w, rid, include_domains, timeout):
    """按 web_search.provider 调对应检索厂商；返回原始结果列表
    [{title,url,content}]（失败/格式异常返回 None），上游 search() 不感知厂商差异。

    tavily：include_domains 走请求体；serper：走 site: 语法拼进查询词，
    organic[].link/snippet 映射成 url/content（其 date 字段归一进 published）。

    非 dict 响应（网关改版、错误页返回列表）当作失败处理，不能让它冒到
    prepare 层变成 500。失败日志只在最终一段记 W-02，避免两段检索时翻倍。
    """
    provider = _provider(w)
    limit = max(1, _int(w, "max_results", 4))
    depth = str(w.get("search_depth") or "basic")
    if provider == "serper":
        url = "https://google.serper.dev/search"
        body = {
            "q": _serper_query(q, include_domains),
            "gl": str(w.get("serper_gl") or "cn"),
            "hl": str(w.get("serper_hl") or "zh-cn"),
            "num": min(100, limit),
        }
        headers = {"Content-Type": "application/json",
                   "X-API-KEY": _api_key(w)}
    else:
        url = "https://api.tavily.com/search"
        body = {
            "query": q[:400],
            # 默认 basic：advanced 召回更宽（长尾政策原文更好）但要 2 credits，
            # 实测把套餐用量烧穿后整条检索 432 全灭（ADR-0089）。要精度就把
            # web_search.search_depth 写成 advanced，撞额度会自动退回 basic。
            "search_depth": depth,
            "max_results": limit,
            "include_answer": False,
            # 要日期：同档内新者优先，且日志里能看出「这是哪年的文件」。
            "include_published_date": True,
        }
        if _DEPTH["degraded"]:
            body["search_depth"] = "basic"
        if include_domains:
            body["include_domains"] = list(include_domains)  # 调用方已归一化
        # 时效过滤默认关：政策原文多半没有发布日期，Tavily 的
        # filter_by_published_date 会把「无日期」的一并删掉——宁可留着让日期参与
        # 排序，也不要静默丢掉《XX 省高考综合改革实施方案》这种常年有效的文件。
        _tr = str(w.get("time_range") or "").strip()
        if _tr:
            body["time_range"] = _tr
        if w.get("filter_by_published_date"):
            body["filter_by_published_date"] = True
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + _api_key(w)}
    t0 = time.time()
    try:
        try:
            data = _post_json(url, body, headers, timeout)
        except Exception as exc:
            # 额度/容量类错误：advanced 要 2 credits，套餐不够时直接 432。
            # 退回 basic 再试一次，并把降级记在进程内，后续查询不再白跑一轮。
            if (provider == "tavily" and body["search_depth"] != "basic"
                    and _capacity_error(exc)):
                _DEPTH["degraded"] = True
                LOG.warning("[%s] W-13 advanced 请求被拒，本进程起退回 basic | %s",
                            rid, _exc_text(exc)[:200])
                body["search_depth"] = "basic"
                data = _post_json(url, body, headers, timeout)
            else:
                raise
    except Exception as exc:
        if include_domains:
            # 官方域优先只是加分项，失败就静默回落全网，不单独记 W-02
            LOG.info("[%s] W-03 官方域优先检索失败（%.1fs），回落全网：%s",
                     rid, time.time() - t0, _exc_text(exc))
        else:
            LOG.warning("[%s] W-02 联网检索失败（%.1fs）：%s", rid, time.time() - t0,
                        _exc_text(exc))
        return None
    if not isinstance(data, dict):
        if not include_domains:
            LOG.warning("[%s] W-02 联网检索响应格式异常（%s）", rid, type(data).__name__)
        return None
    if provider == "serper":
        organic = data.get("organic")
        if not isinstance(organic, list):
            if not include_domains:
                LOG.warning("[%s] W-02 联网检索响应缺 organic：%s",
                            rid, str(data)[:120])
            return None
        return [{"title": it.get("title") or "",
                 "url": it.get("link") or "",
                 "content": it.get("snippet") or "",
                 "published": it.get("date") or ""}
                for it in organic if isinstance(it, dict)]
    return data.get("results") or []


# 同义写法（ADR-0071 同链路，ADR-0091 复测补）：查询说「选科」，官方文件标题
# 偏偏写「选考科目要求」。不互认时河北《2024年拟在河北招生的普通高校招生专业
# 选考科目要求》——最对题的那份官方文件——被当成非主题丢掉，转载站反而上位。
_TOPIC_SYNONYM = {"选科": ("选考",), "选考": ("选科",)}

# 说法别名（2026-12-16 选科类问法实测补）：问法里一个表内词都没有时，
# terms 为空 = 逐条过滤整体失效，栏目页/首页/单招须知照样以 official 进结果。
# 实测「河北 科目选择」「河北 3+1+2 怎么选」两条 official 全是错的（含「最新动态」
# 「通知公告」这类首页栏目）。这类说法语义上就是「选科」，映射回主题词，别让它漏网。
_TOPIC_ALIAS = {"科目选择": "选科", "科目组合": "选科", "3+1+2": "选科"}

# 泛词：只是领域背景，单独命中不足以判定对题。实测「成人高考--河北省教育考试院」
# 标题只含「高考」，点开是成考业务，与高中选科无关；「普通高考」栏目首页同理。
_TOPIC_GENERIC = ("高考", "报考")


_BOCHA_URL = "https://api.bocha.cn/v1/web-search"


def _fetch_bocha(q, w, rid, include_domains, timeout):
    """第二路检索（ADR-0089）：博查返回 isNavigational 与 datePublished。

    只作兜底：Tavily 失败/空手时才顶上，两路同时打会让延迟与费用翻倍，
    而 Tavily 正常时的召回够用。`isNavigational=true` 直接丢——那正是
    「考生咨询台」「普通高考」这类栏目首页（我们靠标题长度猜了很久）。
    """
    key = str(w.get("bocha_api_key") or "").strip()
    if not key:
        return None
    body = {"query": q[:400], "summary": True,
            "count": max(1, _int(w, "max_results", 4)) * 2}
    if include_domains:
        body["include"] = ",".join(include_domains)
    t0 = time.time()
    try:
        data = _post_json(_BOCHA_URL, body, {"Authorization": "Bearer " + key}, timeout)
    except Exception as exc:
        LOG.warning("[%s] W-10 博查检索失败（%.1fs）：%s", rid, time.time() - t0,
                    _exc_text(exc))
        return None
    if not isinstance(data, dict):
        LOG.warning("[%s] W-10 博查响应格式异常（%s）", rid, type(data).__name__)
        return None
    pages = ((data.get("data") or {}).get("webPages") or {}).get("value")
    if not isinstance(pages, list):
        LOG.warning("[%s] W-10 博查响应缺少 webPages", rid)
        return None
    out = []
    for it in pages:
        if not isinstance(it, dict):
            continue
        if it.get("isNavigational"):
            LOG.info("[%s] W-11 丢弃导航页 | %s | %s", rid,
                     str(it.get("siteName") or "")[:24], str(it.get("name") or "")[:40])
            continue
        out.append({"url": it.get("url"), "title": it.get("name"),
                    "content": it.get("summary") or it.get("snippet") or "",
                    "published": it.get("datePublished") or ""})
    return out


def _fetch_any(q, w, rid, include_domains, timeout):
    """Tavily 为主，失败或空手时让博查顶上（ADR-0089）。"""
    raw = _fetch(q, w, rid, include_domains, timeout)
    if raw:
        return raw
    alt = _fetch_bocha(q, w, rid, include_domains, timeout)
    if alt:
        LOG.info("[%s] W-10 博查顶上 %d 条 | 域=%s", rid, len(alt),
                 "、".join(include_domains) if include_domains else "全网")
        return alt
    return raw


def _topic_terms(query):
    """查询主题词：有强词只取强词（赋分/录取…），否则取弱词 + 学科板块。

    同义写法一起进表：terms 里同时有「选科」「选考」，标题写哪个都算命中。
    表内一个词都没有、但说法别名命中的（科目选择/3+1+2 这类），映射回主题词；
    否则 terms 为空，逐条过滤会整体失效（ADR-0091 复测）。
    """
    q = str(query or "")
    strong = [t for t in _POLICY_TOPIC_STRONG if t in q]
    if strong:
        terms = strong
    else:
        terms = [t for t in _POLICY_TOPICS if t in q]
        asp = _aspect_of(q)
        if asp and asp not in terms:
            terms.append(asp)
        for k, v in _TOPIC_ALIAS.items():
            if k in q and v not in terms:
                terms.append(v)
    out = []
    for t in terms:
        for x in (t,) + _TOPIC_SYNONYM.get(t, ()):
            if x not in out:
                out.append(x)
    return out


def _topic_hit(item, terms, title_only=False):
    """单条结果是否命中主题词；terms 为空 = 无从判断，一律不命中（ADR-0090）。

    早先 terms 为空时 fail-open 放行，词表外的问法一来逐条过滤整体失效。
    现在不放行：grade 关时由 _take 把 official 降为 unknown，grade 开时词表
    根本不参与判定（语义判定是主判据）。

    标题优先：official 条目与 PDF 都只看标题。实测两类正文噪声——PDF 抽取乱序
    （河北那条招生章程），以及「夏季高考调整优化实施方案政策问答」正文顺带提
    一句赋分（山东 sdzk.cn）；标题才是这条结果的主题声明。
    """
    title = str((item or {}).get("title") or "")
    content = str((item or {}).get("content") or "")
    url = str((item or {}).get("url") or "").lower().split("?")[0]
    if title_only or url.endswith(".pdf"):
        hay = title
    else:
        hay = title + " " + content
    hits = {t for t in terms if t in hay}
    if not hits:
        return False
    # 泛词（高考/报考）不能单独撑起命中，否则「成人高考」栏目页也算对题。
    specific = [t for t in terms if t not in _TOPIC_GENERIC]
    if specific and not any(t in hits for t in specific):
        return False
    return True


# 语义相关性判定（ADR-0090）：主题判定的主判据，不依赖封闭词表。
# 判定不可用（异常/空输出/坏 JSON）→ 返回 None，调用方保守降级（official 降 unknown），
# 绝不退回词表——词表 miss 时的 fail-open 整池放行就是这条链出过的生产事故。
_GRADE_SYS = (
    "你是检索结果相关性判定器。给定一个家长的问题与若干网页结果，逐条判断该结果是否在讲"
    "该问题所指的教育政策：\n"
    "1. topic_ok：主题对得上（同一政策事项；栏目首页/站内导航/招标公示/成人高考/自考/"
    "考研/教师资格/军士等无关业务一律 false）；\n"
    "2. province_ok：问题点名省份时，结果讲的是同一个省（国家层面文件算 true）；"
    "问题没点名省份时一律 true；\n"
    "3. 现行有效性：已过期的报名/缴费/公示通知不算相关（topic_ok=false）。\n"
    "只输出 JSON 数组：[{\"i\":1,\"topic_ok\":true,\"province_ok\":true}]，"
    "每条结果一项，不要输出数组以外的任何内容。"
)


def _grade_by_llm(items, q, cfg, rid):
    """模型逐条判主题/属地，返回要保留的下标集合（三态，ADR-0090）。

    - set（可为空集）：判定成功；空集 = 模型判全部不相关，调用方清空池走 W-02；
    - None：判定不可用（异常/空输出/坏 JSON），调用方保守降级，绝不回退词表。
    """
    if not items:
        return None
    try:
        import core.llm as _llm
    except Exception:  # 判定层可选：核心模块缺失不影响检索
        return None
    lines = []
    for i, it in enumerate(items, 1):
        lines.append("%d. 标题=%s | 站点=%s | 摘要=%s" % (
            i, str(it.get("title") or "")[:60], it.get("domain") or "",
            str(it.get("content") or "")[:160]))
    msgs = [{"role": "system", "content": _GRADE_SYS},
            {"role": "user", "content": "问题：%s\n\n结果：\n%s" % (q, "\n".join(lines))}]
    try:
        w = cfg.get("web_search") or {}
        text = _llm.llm_complete(cfg, msgs,
                                 max_tokens=int(w.get("grade_max_tokens") or 500),
                                 temperature=0.0, timeout=8)
    except Exception as exc:
        LOG.warning("[%s] W-12 语义判定不可用（%s: %s）", rid,
                    type(exc).__name__, str(exc)[:100])
        return None
    raw = str(text or "")
    # 非贪婪截取首个 [ 到首个 ]（ADR-0090）：数组后若还有带方括号的文字，
    # 贪婪匹配会吞到末个 ] 导致解析失败。
    m = re.search(r"\[.*?\]", raw, re.S)
    if not m:
        LOG.warning("[%s] W-12 语义判定输出无 JSON 数组 | 原文=%s", rid, raw[:80])
        return None
    try:
        arr = json.loads(m.group(0))
    except Exception:
        LOG.warning("[%s] W-12 语义判定 JSON 解析失败 | 原文=%s", rid, raw[:80])
        return None
    if not isinstance(arr, list):
        LOG.warning("[%s] W-12 语义判定输出不是 JSON 数组 | 原文=%s", rid, raw[:80])
        return None
    keep = set()
    for ent in arr:
        if not isinstance(ent, dict):
            continue
        try:
            i = int(ent.get("i"))
        except Exception:
            continue
        if 1 <= i <= len(items) and ent.get("topic_ok") and ent.get("province_ok", True):
            keep.add(i - 1)
    return keep


def _demote_official(entry, log, tag, rid):
    """official 降为 unknown 保留（ADR-0090，宁少一条、不错一条）。

    _take 内词表无从判定（W-05）与池级判定不可用（W-12）共用：字段更新
    只此一处，避免两处成形的降级逻辑改漏。
    """
    if entry.get("tier") != "official":
        return entry
    entry["tier"] = "unknown"
    entry["official"] = False
    log("[%s] %s | %s | %s", rid, tag,
        entry.get("domain") or "", str(entry.get("title") or "")[:40])
    return entry


def search(question, cfg, rid="-", provinces=None):
    """Tavily（失败时博查兜底）检索，返回 [{title,url,content,domain,tier,official}]。

    只取 max_results 条、content 原样（Tavily 已做正文抽取），域名按规则表
    打三档标签。问题原样作为查询词——编排层已保证只在「本地没有」时才来。

    official_first 打开时先限定官方域搜一次（超时压到 6 秒），搜到的条目逐条
    按查询主题词核对（ADR-0091，如问河北赋分却搜到招标公告/招生章程 PDF），
    不足 max_results 时用全网结果补位；补位结果仍按域名打 tier——凡不在官方
    域表里的就是 unknown，转载页不会因为落在 edu.cn 就继承 official。
    """
    w = web_cfg(cfg)
    if not enabled(cfg):
        return []
    q = str(question or "").strip()
    if not q:
        return []
    official = _official_rules(w, rid)
    unofficial = _rules(w, "content_farm_domains", DEFAULT_UNOFFICIAL)
    timeout = max(1, _int(w, "timeout", 10))
    limit = max(1, _int(w, "max_results", 4))
    # ADR-0075：问题没点名省份时，用档案省份兜底限定官方域（否则北京题会
    # 挂到湖南/河南考试院的官方文件）。档案省份由编排层用 child 归一后传入，
    # 本模块不反向依赖 core.child。
    named = _provinces_in(q)
    provs = named or list(provinces or [])
    pdom = official_domains_for(provs)
    if pdom:
        LOG.info("[%s] W-07 省级官方域 | 省=%s（%s）| 域=%s",
                 rid, "、".join(provs), "问题点名" if named else "档案兜底",
                 "、".join(pdom))
    t_all = time.time()
    # 有省份时官方域只剩「国家层面 + 该省考试机构域」（ADR-0091；edu.cn 见 ADR-0081）：他省考试院
    # 与整套 edu.cn 都不再升格为 official；回落到全网的结果同样按此打档。
    tier_rules = _official_for(provs, official, pdom)
    # 只对 official_first 的调用逐条核主题：详细规划/直答检索靠的是召回，
    # 多核一遍会把学习计划类结果误杀。
    # topic_grade 默认开（ADR-0090）：主题判定以模型语义判定为主，字符串词表只在
    # grade 关（显式 topic_grade=false 的实验回退）时使用；模型不可用时保守降级
    # （official 降 unknown），不再回退词表——词表 miss 的 fail-open 是事故根因。
    grade = bool(w.get("topic_grade", True)) and bool(w.get("official_first"))
    terms = _topic_terms(q) if (w.get("official_first") and not grade) else []
    cap = limit * 2 if grade else limit
    seen = set()
    raw_n = 0

    def _take(raw, room):
        """原始 results → 带 tier 的字典：去重、裁正文、逐条核主题。"""
        kept = []
        for res in raw or []:
            if len(kept) >= room:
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
            tier = _tier(domain, tier_rules, unofficial)
            national = in_prov = False
            if provs:
                # 整域规则 gov.cn 同时覆盖省级 *.gov.cn——「河北」题挂上开封市政府、
                # 12371 党建网就是这么来的（ADR-0091 复测）。判定沿用挂链闸门同一套
                # （ADR-0071/0075）：国家层面看 is_national_domain，本省看省域表别名。
                national = is_national_domain(domain) or domain.endswith(".www.gov.cn")
                in_prov = domain_in_province(domain, provs)
                if not national and not in_prov and domain.endswith(".gov.cn"):
                    # 他省/他市政府站发的是别的省的政策文件：放进来只会占名额
                    # （河北题里的福建教育厅问答）。高校站/媒体站仍留 unknown 作参考。
                    LOG.info("[%s] W-05 丢弃他省政府站 | %s | %s",
                             rid, domain, str(res.get("title") or "")[:40])
                    continue
            row = {
                "title": str(res.get("title") or url)[:120],
                "url": url,
                "content": content[:_CONTENT_CLIP],
                "domain": domain,
                "tier": tier,
                "official": tier == "official",
                "published": _norm_date(res.get("published_date") or res.get("published")),
            }
            # 降级统一走 _demote_official（ADR-0090）：字段更新只此一处，
            # 日后加第三字段不会在此处漏改。
            # ① 他省 official 域（非国家、非本省）：降为 unknown 保留作参考。
            if provs and row["tier"] == "official" and not (national or in_prov):
                row = _demote_official(row, LOG.info,
                                       "W-05 他省 official 降级", rid)
            # official 条目只看标题（ADR-0091 线上补强）：正文顺带一句主题词
            # 不能让它冒充政策依据；非 official 条目仍用标题 + 正文，留住转载页的召回。
            if terms:
                if not _topic_hit(res, terms, title_only=(row["tier"] == "official")):
                    LOG.info("[%s] W-05 丢弃非主题条目 | tier=%s | %s | %s",
                             rid, row["tier"], domain, str(res.get("title") or "")[:40])
                    continue
            if not terms and not grade and row["tier"] == "official":
                # grade 关 + 词表 miss（ADR-0090）：主题无从判定时不得 fail-open 放行——
                # official 降为 unknown 保留进池当参考，宁少一条、不错一条。
                row = _demote_official(row, LOG.info,
                                       "W-05 主题无从判定，official 降级", rid)
            kept.append(row)
        return kept

    pool = []
    if w.get("official_first") and (official or pdom):
        # 点名了省份：只在该省官方域里搜（无省域表时退回通用官方域）。
        # 档案兜底（ADR-0075）：省域只是补充，通用官方域必须一起搜，
        # 否则「强基计划」这类全国题会被限死在北京考试院。
        primary = _fetch_domains((pdom or official) if named else tier_rules)
        raw = _fetch_any(q, w, rid, primary, min(timeout, 6))
        raw_n += len(raw or [])
        pool = _take(raw, cap)
        if not pool and named and pdom:
            # 本省域空手：退一步用通用官方域（国务院/教育部），仍空则回落全网。
            raw = _fetch_any(q, w, rid, _fetch_domains(official), min(timeout, 6))
            raw_n += len(raw or [])
            pool = _take(raw, cap)
        if pool:
            LOG.info("[%s] W-03 官方域优先命中 %d 条（过滤后）| 域=%s",
                     rid, len(pool),
                     ("本省·" + "、".join(provs)) if pdom else "通用")
    if len(pool) < cap:
        raw = _fetch_any(q, w, rid, None, timeout)
        raw_n += len(raw or [])
        pool.extend(_take(raw, cap - len(pool)))
    if grade and pool:
        keep = _grade_by_llm(pool, q, cfg, rid)
        if keep is None:
            # 判定不可用（ADR-0090）：保守降级——official 降为 unknown 保留，
            # 绝不退回封闭词表（词表 miss = fail-open 整池放行的根因），也不整池清空。
            n_deg = 0
            for x in pool:
                if x["tier"] == "official":
                    n_deg += 1
                    _demote_official(x, LOG.warning,
                                     "W-12 语义判定不可用，official 降级", rid)
            LOG.warning("[%s] W-12 语义判定不可用，official 降级 %d 条", rid, n_deg)
        else:
            dropped = [x for i, x in enumerate(pool) if i not in keep]
            for x in dropped[:4]:
                LOG.info("[%s] W-05 语义判定丢弃非主题 | %s | %s",
                         rid, x["domain"], x["title"][:40])
            pool = [x for i, x in enumerate(pool) if i in keep]
    # 同档内新者优先（ADR-0089）：先按日期倒序，再稳定按档位——旧年度的
    # 实施方案不该压过今年更新的问答，但 official 仍永远排在 unknown 前面。
    pool.sort(key=lambda x: x.get("published") or "", reverse=True)
    pool.sort(key=lambda x: _TIER_RANK.get(x["tier"], 9))
    out = pool[:limit]
    counts = {t: sum(1 for x in out if x["tier"] == t)
              for t in ("official", "unofficial", "unknown")}
    if out:
        LOG.info("[%s] W-01 联网检索 | %d 条（官方 %d / 非官方 %d / 未标注 %d）| %.1fs",
                 rid, len(out), counts["official"], counts["unofficial"],
                 counts["unknown"], time.time() - t_all)
    else:
        # 空手只留普通日志，W-02 由 server 统一记，避免同一事件两个码
        LOG.info("[%s] 联网检索空手（响应 %d 条，过滤后 0 条）| %.1fs",
                 rid, raw_n, time.time() - t_all)
    return out
