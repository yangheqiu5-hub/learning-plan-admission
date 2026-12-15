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
import json
import os
import re
import time
import urllib.parse
import urllib.request

import qclog
from core.config import DATA

LOG = qclog.get("app")

# 默认官方域：命中即标「网络来源（官方）」，提示词里官方优先采信。
# 规则语义统一为「相等或子域」——gov.cn 覆盖 *.gov.cn，不需要写星号。
#
# ⚠ 2026-12-14 起**不含 edu.cn**（与 edu-harness 对齐）：edu.cn 是「中国教育和科研
# 计算机网」，下面的考试院（shmeea/bjeea 之外的多数省）、院校、研究中心、媒体转载
# 全在这一域里。按相等或子域判，武汉学院、西南大学研究中心、郑州大学、中国教育在线
# 全被标成「官方」（2026-12-08 上海题 4 条「官方」全是这几家）。省级考试院走
# data/province_official.json（问某省时只认该省域），国家层面只认 www.gov.cn /
# moe.gov.cn / yz.chsi.com.cn（见 NATIONAL_HOSTS）。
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
# 政策题分层判据（2026-12-10，ADR-0073 补四收口）：_POLICY_TOPICS 里的词按
# 「是否自带政策对象」分两档，仅供 server._policy_need 单一消费点使用——
# 追问判定/借主语/相关性核对仍读整表 _POLICY_TOPICS，口径不变（定律一）。
#   强词：本身就是政策对象（赋分/录取…），单命中即政策题；
#   话题词：只是领域背景（选科/高考/报考），「选科时特别纠结怎么办」问的是
#   方法/心理不是政策——需与下面的对象词共现才算政策查询意图（定律二：
#   看信息量不看字面量）。
_POLICY_TOPIC_STRONG = ("赋分", "等级考", "合格考", "招生", "志愿",
                        "录取", "分数线", "批次", "强基", "综合评价")
_POLICY_TOPIC_SOFT = ("选科", "选考", "高考", "报考")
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
            a = str(a or "").strip().lower()
            if a and a in host:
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
    topics = [t for t in _POLICY_TOPICS if t in prev]
    if not topics:
        asp = _aspect_of(prev)
        if asp:
            topics = [asp]
    if not topics:
        return q
    # 去重且最多三个主题词，太多会把查询稀释
    seen, picked = set(), []
    for t in topics:
        if t not in seen:
            seen.add(t)
            picked.append(t)
    return "%s %s" % (q, " ".join(picked[:3]))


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
    """联网 provider：缺省 tavily；serper 用于 2026-12-15 起的临时顶档。"""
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


def _post_json(url, body, headers, timeout):
    """POST 一个 JSON 请求；强制绕过系统代理，并拒绝重定向（防 api_key 被转发）。"""
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _fetch(q, w, rid, include_domains, timeout):
    """按 web_search.provider 调对应检索厂商；统一返回原始结果列表
    [{title,url,content}]（失败/格式异常返回 None），上游 search() 不感知厂商差异。

    tavily：include_domains 走请求体；serper：走 site: 语法拼进查询词，
    organic[].link/snippet 映射成 url/content。

    非 dict 响应（网关改版、错误页返回列表）当作失败处理，不能让它冒到
    prepare 层变成 500。失败日志只在最终一段记 W-02，避免两段检索时翻倍。
    """
    provider = _provider(w)
    limit = max(1, _int(w, "max_results", 4))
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
            "search_depth": "basic",
            "max_results": limit,
            "include_answer": False,
        }
        if include_domains:
            body["include_domains"] = list(include_domains)  # 调用方已归一化
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + _api_key(w)}
    t0 = time.time()
    try:
        data = _post_json(url, body, headers, timeout)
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
    if provider == "serper":
        organic = data.get("organic")
        if not isinstance(organic, list):
            if not include_domains:
                LOG.warning("[%s] W-02 联网检索响应缺 organic：%s",
                            rid, str(data)[:120])
            return None
        return [{"title": it.get("title") or "",
                 "url": it.get("link") or "",
                 "content": it.get("snippet") or ""}
                for it in organic if isinstance(it, dict)]
    return data.get("results") or []


def _relevance_ok(results, query):
    """官方域优先搜到的结果，是不是真的在讲查询的主题？（ADR-0063）

    只看「主题词」不看省名：查询「河北呢 选科」里，省名（河北）能匹配到
    「河北省第四次全国农业普查」「河北大学」，但真正的问题是选科——所以
    拿主题词（选科/高考/赋分…）去核，一个都对不上就判定不相关、回落全网。
    查询本身没有主题词时无从判断，一律放行（保持旧行为）。
    """
    q = str(query or "")
    topics = [t for t in _POLICY_TOPICS if t in q]
    asp = _aspect_of(q)
    if asp:
        topics.append(asp)
    if not topics:
        return True
    for r in results or []:
        hay = (str(r.get("title") or "") + " " + str(r.get("content") or ""))
        if any(t in hay for t in topics):
            return True
    return False


def search(question, cfg, rid="-", provinces=None):
    """联网检索（provider 见 web_search.provider，支持 tavily / serper），
    返回 [{title,url,content,domain,tier,official}]；失败返回 []。

    只取 max_results 条、content 原样（厂商已做正文/摘要抽取），域名按规则表
    打三档标签。问题原样作为查询词——编排层已保证只在「本地没有」时才来。

    official_first 打开时先限定官方域搜一次（超时压到 6 秒），空手**或搜到的
    官方页与查询主题不相关**（ADR-0063，如问河北选科却搜到河北农业普查）
    再放开全网。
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

    results = None
    if w.get("official_first") and (official or pdom):
        if named:
            # 点名了省份：先只在该省官方域里搜（此前用通用域，edu.cn 把院校站也放进来了）
            primary = pdom or official
        else:
            # 档案兜底（ADR-0075）：省域只是补充，通用官方域必须一起搜，
            # 否则「强基计划」这类全国题会被限死在北京考试院。
            primary = list(official) + [d for d in pdom if d not in official]
        results = _fetch(q, w, rid, primary, min(timeout, 6))
        # 省域限定检索本身就是相关性保证，不再用主题词卡它。实测：上海考试院
        # 的「上海招考热线」首页标题里没有「选科」二字，被 _relevance_ok 判成
        # 不相关 → W-05 回落通用官方域 → 检回中国大学生在线、北京教育考试院。
        if results and not named and not _relevance_ok(results, q):
            # 官方域有结果但文不对题：不能拿它当政策依据（家长点开是农业普查）。
            # 回落全网再搜一轮，官方条目仍会优先排（其 tier 更高）。
            LOG.warning("[%s] W-05 官方域结果与查询主题不相关，回落全网 | 查询=%s | 官方页标题=%s",
                        rid, q[:40], str((results[0] or {}).get("title") or "")[:40])
            results = None
        if not results and pdom:
            # 本省域空手：退一步用通用官方域（国务院/教育部），仍空则回落全网。
            results = _fetch(q, w, rid, official, min(timeout, 6))
            if results and not _relevance_ok(results, q):
                results = None
        if results:
            LOG.info("[%s] W-03 官方域优先命中 %d 条 | 域=%s",
                     rid, len(results), ("本省·" + "、".join(provs)) if pdom else "通用")
    if not results:
        results = _fetch(q, w, rid, None, timeout)
    if results is None:
        return []

    tier_rules = list(official)
    for d in pdom:
        if d not in tier_rules:
            tier_rules.append(d)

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
        tier = _tier(domain, tier_rules, unofficial)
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
