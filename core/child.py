# -*- coding: utf-8 -*-
"""孩子档案的解析：年级归一化、时间轴折算、区县抽取、档案冲突检测。

所有「从档案/原话推出事实」的算术都集中在这里，
模型不该自己拿年级减高考年份，也不该自己判断两个年级写法是否等价。
"""
import json
import os
import re
import time

import qclog

LOG = qclog.get("app")

_CN_NUM = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6"}


_NUM_CN = {"1": "一", "2": "二", "3": "三"}


# 幼儿园三档放最前，但年级序号仍以「一年级」为 0（幼儿园大班 = -1）：
# 这样 gaokao_year / timeline_facts / derived_slot_value 里的 12-i 公式一个字都不用改。
KINDER_SEQ = ["幼儿园小班", "幼儿园中班", "幼儿园大班"]


GRADE_SEQ = KINDER_SEQ + ["一年级", "二年级", "三年级", "四年级", "五年级", "六年级",
                          "初一", "初二", "初三", "高一", "高二", "高三"]

# 省级区划名（ADR-0061 省份槽位）：问题点名省份用。只收全称与省名裸词
# （「河北」「上海市」「内蒙古自治区」都靠全词包含命中），不收单字简称——
# 「冀」「京」「粤」在自然句里误伤太多（「京郊」「粤菜」）。港澳台教育
# 口径特殊，但点名就抽出来，交给联网兜底去查对应官方来源。
PROVINCE_SEQ = ["北京", "上海", "天津", "重庆",
                "河北", "山西", "辽宁", "吉林", "黑龙江",
                "江苏", "浙江", "安徽", "福建", "江西", "山东",
                "河南", "湖北", "湖南", "广东", "海南",
                "四川", "贵州", "云南", "陕西", "甘肃", "青海",
                "内蒙古", "广西", "西藏", "宁夏", "新疆",
                "台湾", "香港", "澳门"]


# 两字以上的口语简称（ADR-0071 补）：只归一，不单独返回。单字简称继续不收——
# 「苏教版」「鲁教版」「沪教版」这类教材版本会把单字误判成省份，误报比漏报代价高。
PROVINCE_ALIAS = {"内蒙": "内蒙古"}


# 3+3（6 选 3）省份：2014 首批（上海、浙江）+ 2017 第二批（北京、天津、山东、海南）。
# 其余已改革省份走 3+1+2。表只用于「本问题讲的制度是否对得上」这类一致性判定
# （ADR-0087 政策原文挂链闸门），不用于任何分数/录取口径。
MODE_3PLUS3_PROVINCES = ("北京", "上海", "浙江", "天津", "山东", "海南")

_MODE_3PLUS12 = re.compile(r"3\s*[+＋]\s*1\s*[+＋]\s*2")
_MODE_3PLUS3 = re.compile(r"3\s*[+＋]\s*3|6\s*选\s*3|七\s*选\s*3")


def question_mode(text, child=None):
    """问题点名了哪种选科模式？返回 "3+1+2" / "3+3" / ""（没点名，调用方不判）。

    ADR-0087：政策原文清单只挂「与本题同制度」的文件。实测起因：问
    「3+1+2 模式下首选物理还是历史」，问句没点名省份 → 挂链按档案省份（北京）
    兜底，把「北京市 2026 年招生工作规定」（3+3 口径）挂进清单，而正文刚说过
    「北京是 6 门自由选 3 门，拿北京攻略套 3+1+2 会判断错」。标题里没有模式词，
    只能靠省级制度归属判——两套模式互斥且省份固定，用 MODE_3PLUS3_PROVINCES 卡。
    一句话里两套模式都出现（对比题）时返回空：两侧都要给，不判冲突。
    """
    t = str(text or "")
    if not t:
        return ""
    has12 = bool(_MODE_3PLUS12.search(t))
    has3 = bool(_MODE_3PLUS3.search(t))
    if has12 and has3:
        return ""
    if has12:
        return "3+1+2"
    if has3:
        return "3+3"
    # ADR-0100：题面只要点名了省份（且没有同时点名多省对比），省份本身就是制度证据；
    # 题面完全没点名时，非全国性问法才继承孩子的档案省份。
    # 不能用档案兜底覆盖「全国/外省/多省」口径，也不能把「3+1+2 与 3+3 对比」判边。
    provs = explicit_province(t)
    if len(provs) == 1:
        return province_mode(provs[0])
    if len(provs) > 1:
        return ""
    if any(w in t for w in ("全国", "国家", "教育部", "外省", "异地", "各省", "通用", "不分省")):
        return ""
    child = child or {}
    if isinstance(child, dict):
        prov = str(child.get("province") or "").strip()
        if prov:
            return province_mode(prov)
    return ""


def province_mode(province):
    """某省的选科模式："3+3" / "3+1+2" / ""（不在表里就不判）。"""
    p = str(province or "").strip()
    if not p:
        return ""
    return "3+3" if p in MODE_3PLUS3_PROVINCES else "3+1+2"


def explicit_province(text):
    """问题里点名了哪些省份（ADR-0061）？返回按 PROVINCE_SEQ 顺序去重的列表。

    只做「点名了谁」，不做任何取舍——「北京和河北哪个 3+3」两省都算点名，
    挂链白名单取并集（两省的文件都可挂）；联网与覆盖判定由调用方拿这份
    清单自己组合。没点名返回空列表（调用方回落档案省份，不触发过滤）。

    ADR-0071：先把两字简称归一成全称（「内蒙」→「内蒙古」）再匹配，返回的
    一律是标准名；单字简称仍不收。
    """
    t = str(text or "")
    if not t:
        return []
    for alias, full in PROVINCE_ALIAS.items():
        if alias in t:
            t = t + " " + full
    return [p for p in PROVINCE_SEQ if p in t]


GRADE_BASE = len(KINDER_SEQ)


CITY_WORDS = ["北京", "上海", "天津", "重庆", "广州", "深圳", "杭州", "南京", "苏州", "成都", "武汉", "西安", "济南", "青岛", "郑州", "长沙", "合肥", "福州", "厦门", "宁波", "无锡", "石家庄", "太原", "沈阳", "大连", "长春", "哈尔滨", "南昌", "昆明", "贵阳", "南宁", "海口", "兰州", "银川", "西宁", "乌鲁木齐", "呼和浩特"]


DISTRICT_STOP = {"学区", "社区", "园区", "城区", "小区", "考区", "赛区", "辖区", "厂区", "景区",
                 "山区", "灾区", "营区", "防区", "跨区", "市区", "郊区", "本区", "外区", "分区",
                 # 「北京地区的高考选科政策」曾把「北京地+区」当区名候选、剥掉「北京」
                 # 前缀后剩纯泛词「地区」，跟档案「海淀区」比出假冲突，问诊第一句
                 # 就岔去问「按哪个算」（2026-11-18 实测）。补齐常见泛词：
                 "地区", "区域", "片区", "校区", "教区", "矿区", "库区", "禁区",
                 "雷区", "盲区", "误区", "战区"}


def loc_of(child):
    """province/city 同名（直辖市）时去重，输出到区县级。"""
    parts = []
    for k in ("province", "city", "district"):
        v = (child.get(k) or "").strip()
        if v and v not in parts:
            parts.append(v)
    return "".join(parts)


GAOKAO_WORDS = ("高考", "大学", "留学", "港", "志愿", "DSE", "JUPAS", "申请")

COUNTRY_WORDS = ("港", "香港", "新加坡", "留学", "出国", "海外", "签证", "DSE",
                 "JUPAS", "受养人", "移民", "境外", "国际生")


def grade_idx(child):
    """年级 → 序号（一年级=0 … 高三=11，幼儿园大班=-1），认不出返回 None。

    倒序匹配：「二年级」是「高二年级」的子串，正序会把高二认成二年级。
    返回值扣掉 GRADE_BASE，让幼儿园落在负数上，12-i 这类公式对全学段通用。
    """
    g = (child or {}).get("grade") or ""
    for i in range(len(GRADE_SEQ) - 1, -1, -1):
        x = GRADE_SEQ[i]
        if x and x in g:
            return i - GRADE_BASE
    return None


GRADE_MAX = len(GRADE_SEQ) - 1 - GRADE_BASE  # 高三 = 11


def school_year(now=None):
    """当前学年的起始年：9 月起算本年，1—8 月仍算上一年。

    年级 9 月才升级，日历年 1 月 1 日就 +1。拿日历年份减年级，每年
    1—8 月算出的高考年份都会晚一年。
    """
    t = now or time.localtime()
    return t.tm_year if t.tm_mon >= 9 else t.tm_year - 1


def grade_since_of(child):
    """档案里的年级锚点：填写该年级时所处的学年起始年。缺失/非法返回 None。"""
    v = (child or {}).get("grade_since")
    try:
        y = int(v)
    except (TypeError, ValueError):
        return None
    return y if 2000 <= y <= 2100 else None


def current_grade(child, now=None):
    """把「填档案那年的年级」推到当前年级；没有锚点原样返回。

    年级是会变的投影，锚点（哪个学年读几年级）才是不会变的事实。
    没有这一步，家长一年不更新档案，2036 年的高考会被算成 2037——
    而且「距今 N 年」只由年级决定，输出内部自洽，错得看不出来。
    """
    g = ((child or {}).get("grade") or "").strip()
    base = grade_idx({"grade": g})
    since = grade_since_of(child)
    if base is None or since is None:
        return g
    i = base + (school_year(now) - since)
    if i > GRADE_MAX:      # 已经过了高三：停在高三，不新增「已毕业」状态
        i = GRADE_MAX
    if i < -GRADE_BASE:    # 锚点在未来（填错）：夹到幼儿园小班
        i = -GRADE_BASE
    return GRADE_SEQ[i + GRADE_BASE]


def with_current_grade(child, now=None):
    """读档案时用：返回年级已推到当前的浅拷贝，原始档案不动。"""
    if not child:
        return child
    g = current_grade(child, now)
    if g == (child.get("grade") or ""):
        return child
    out = dict(child)
    out["grade"] = g
    return out


def stamp_grade_anchor(child, prev=None):
    """保存档案时写入锚点：年级没变就沿用旧锚点，变了就锚到当前学年。

    只信「上一次落盘的年级 + 它的锚点」，不信客户端送来的 grade_since：
    前端会把 GET 回来的旧锚点和改过的年级一起回存，直接采信就会把
    「刚改成初一」锚在 2024 上，读出来变成初三。
    """
    if not child:
        return
    g = child.get("grade") or ""
    if grade_idx({"grade": g}) is None:
        child.pop("grade_since", None)
        return
    prev = prev or {}
    if (prev.get("grade") or "") == g and grade_since_of(prev):
        child["grade_since"] = grade_since_of(prev)
        return
    child["grade_since"] = school_year()


def gaokao_year(child):
    """按年级推算高考年份：小学一年级 2026 入学 → 2038 高考。"""
    i = grade_idx(child)
    if i is None:
        return None
    return school_year() + (12 - i)


def years_to_gaokao(child):
    i = grade_idx(child)
    return None if i is None else 12 - i


def timeline_facts(child):
    """把年级折算成关键节点年份，写进档案摘要给模型直接用。

    不写这一段，模型就会自己拿「三年级」去减高考，实测能算出「距高考 5-6 年」
    （实际 10 年）。算术是我们该做的事，不该让它猜。

    每个节点都要带自己的「距今 N 年」：只给高考带年数时，模型遇到「小升初」
    没数可引，会借用高考的 10 年写成「距离小升初约 10 年」（2026-12 实测）。
    """
    i = grade_idx(child)
    if i is None:
        return ""
    y = school_year()
    marks = []
    if i <= 5:
        marks.append("%d 年小升初（距今 %d 年）" % (y + 6 - i, 6 - i))
    if i <= 8:
        marks.append("%d 年中考（距今 %d 年）" % (y + 9 - i, 9 - i))
    marks.append("%d 年高考（距今 %d 年）" % (y + 12 - i, 12 - i))
    return "时间轴：" + "、".join(marks)


def child_brief(child):
    if not child:
        return "未填写档案"
    parts = []
    if child.get("grade"):
        parts.append(child["grade"])
    loc = loc_of(child)
    if loc:
        parts.append(loc)
    tl = timeline_facts(child)
    if tl:
        parts.append(tl)
    if child.get("name"):
        parts.insert(0, child["name"])
    return "｜".join(parts) if parts else "档案待完善"


def norm_grade(g):
    """把年级统一成档案下拉里的写法（一年级…六年级 / 初一…初三 / 高一…高三）。

    不做这一步，「高一」和「高中一年级」会被当成两个不同年级：家长档案里选的是
    「高一」，提问写「高中一年级」，就弹一条「档案记的是高一，按哪个算」的假冲突。
    年级是同一件事的不同说法，比对前必须先归一到同一个表示。
    """
    g = (g or "").strip()
    if not g:
        return ""
    m = re.match(r"^(?:幼儿园)?\s*([小中大])班$", g)
    if m:
        return "幼儿园" + m.group(1) + "班"
    m = re.match(r"^(?:小学)?([一二三四五六1-6])年级$", g)
    if m:
        return _CN_NUM.get(m.group(1), m.group(1)) + "年级"
    m = re.match(r"^(初|高)(?:中)?([一二三1-3])(?:年级)?$", g)
    if m:
        n = _CN_NUM.get(m.group(2), m.group(2))
        return m.group(1) + _NUM_CN.get(n, "一")
    m = re.match(r"^([七八九789])年级$", g)
    if m:
        return {"七": "初一", "八": "初二", "九": "初三",
                "7": "初一", "8": "初二", "9": "初三"}[m.group(1)]
    return g


def guess_grade(text):
    # 幼儿园必须带前缀才认：「大班课」「小班教学」这类说法否则会被误伤
    m = re.search(r"幼儿园\s*([小中大])班", text)
    if m:
        return "幼儿园" + m.group(1) + "班"
    # 先认「初/高」，再认「X 年级」。顺序反了的话「高中一年级」会被下面那条
    # 抓成「一年级」——小学三年级，跟高一差了六年，后续推算全歪。
    m = re.search(r"(初|高)中?([一二三1-3])(?:年级)?", text)
    if m:
        return m.group(1) + "中" + m.group(2) + "年级"
    m = re.search(r"(小学)?([一二三四五六七八九1-9])年级", text)
    if m:
        n = m.group(2)
        return "小学" + n + "年级" if n in "123456" else n + "年级"
    return None


# 冲突检测用的锚点词表：说别人的孩子、回忆过去的年级，都不该跟档案比。
# 年级词前置窗口内：负锚命中 → 跳过；正锚命中 → 才认。缺锚点的裸年级
# （「高二选科怎么选」）不比——冲突检测宁可漏报（剧本侧有模型语义双保险
# 兜底），不误报（误报会让问诊第一句岔去问「按哪个算」）。
_GRADE_OTHER = re.compile(r"别人家|邻居家|邻居|隔壁|人家|同学|朋友|亲戚|表哥|表姐|"
                          r"堂哥|堂姐|哥哥|姐姐|弟弟|妹妹|小明|小红|小华|听说|据说|"
                          r"传说|大多|一般|别人")
_GRADE_PAST = re.compile(r"小时候|当年|以前|曾经|毕业|之前|从|自从|开始")
_GRADE_SELF = re.compile(r"孩子|我家|咱家|娃|儿子|女儿|现在|目前|当下|马上|"
                         r"即将|要上|读|升入|上初|上高|进入")


def self_grade(text):
    """「指本孩子当下年级」的说法（guess_grade 的冲突检测版）。

    guess_grade 有提就抽，槽位填充用它没问题；但冲突比对要求这句话在
    陈述「我家孩子现在的年级」——「别人家孩子三年级」「从一年级就开始
    学钢琴」跟档案比都是假冲突（2026-11-18 实测 10 例 6 误报）。
    候选按幼儿园 → 初/高 → X年级 的顺序过锚点筛，第一个过筛的生效。
    """
    text = text or ""
    cands = []
    m = re.search(r"幼儿园\s*([小中大])班", text)
    if m:
        cands.append((m.start(), "幼儿园%s班" % m.group(1)))
    for m in re.finditer(r"(初|高)中?([一二三1-3])(?:年级)?", text):
        cands.append((m.start(), m.group(1) + "中" + m.group(2) + "年级"))
    for m in re.finditer(r"(?:小学)?([一二三四五六七八九1-9])年级", text):
        n = m.group(1)
        cands.append((m.start(), "小学" + n + "年级" if n in "123456" else n + "年级"))
    for start, g in cands:
        window = text[max(0, start - 12):start]
        if _GRADE_OTHER.search(window) or _GRADE_PAST.search(window):
            continue
        if _GRADE_SELF.search(window):
            return g
    return None

# ——「这句话到底算不算在说自家孩子现在的年级」———————————————
# 槽位填 grade 时必须问这一句：家长列举学段（「小学三、四、五、六年级」）、
# 泛指（「一二年级要不要学奥数」）、描述课本（「三年级的内容孩子都跟不上」）
# 都不是在说自家孩子是哪年级，这时候要用档案里的年级（ADR-0042）。
# 这里和 self_grade 的区别：self_grade 是冲突检测版，缺锚点一律不认；
# 槽位版按「说了几个年级词」分级认——
#   只有一个年级词、且不是列举 → 认（「三年级开始学奥数合适吗」）；
#   多个年级词 → 只认带自家锚点、且认出来的是列举里的某一个（「三、四、五、六年级」）。
_GRADE_RUN = re.compile(r"幼儿园\s*[小中大]班|初[一二三](?:年级)?|[七八九]年级|"
                        r"高[一二三](?:年级)?|高中[一二三]年级|(?:小学)?[一二三四五六]年级")
_GRADE_SPAN = re.compile(r"幼儿园|学前|小学|初中|高中|中职|大学")
_SEP = "，,、。；;：:"
# 「三年级的内容」「三年级的东西」「五年级的卷子」——说的是材料，不是孩子
_BOUND = re.compile(r"^[的之][^，。；,]{0,2}?(?:东西|内容|知识点?|课本|教材|课程|卷子|书|课)")
# 「孩子幼儿园大班」是家长在报年级，「孩子幼儿园大班怎么教」说别人 —— 只有紧接这个名词才算
_SELF_NOUN = re.compile(r"孩子|娃|儿子|女儿|我家|咱家|我")
# 「我家娃读初一」「读高二」——带读/上学动作的学段词，是家长在说自家孩子换学段了
_EXPLICIT_CROSS = re.compile(r"^[初高][一二三]$")
# 「初二数学考 70 分」——年级词打头的，多半是在说那门课/那次考试，不是在报自家孩子年级
_LEAD_TOPIC = re.compile(r"^(?:[初高][一二三]|(?:小学)?[一二三四五六]年级)(?:的)?(?=数学|语文|英语|物理|化学|科学|考|题|课)")
# 家里有两个孩子时说「三年级的是老二」「老大三年级，老二五年级」，说的不是档案里那个孩子
_DEICTIC = re.compile(r"老二|老大|小的|大的|俩|两个|三个|分别|各自")
_MULTI_CHILD = re.compile(r"^[，,、]?\s*(?:(?:是|就是|上|读|在|的那个|的那个孩子|的)\s*)?(?:老二|老大|小的|大的|两个|俩|三个)")


def seq_grades(text):
    """原文里出现的年级词，按出现顺序返回 (位置, 原文, 学段)。"""
    return [(m.start(), m.group(0), _grade_span(m.group(0))) for m in _GRADE_RUN.finditer(text or "")]


# 列举式年级（ADR-0052/0053）：「小学三、四、五、六年级」「三四五年级」「三到六年级」
# 「初一、初二」「七、八年级」。
# `_GRADE_RUN` 要求「数字+年级」完整 token，顿号拆开的裸数字（三、四、五）不产生
# token，finditer 只会漏抓到末尾那个「六年级」——列举意图在 seq_grades 层看不到。
_ENUM_DUN_ANY = re.compile(
    r"(?:初[一二三]|[一二三四五六七八九]|高[一二三])(?:年级)?"
    r"(?:\s*[、，,和与及~]\s*(?:初[一二三]|[一二三四五六七八九]|高[一二三])(?:年级)?)+")
_ENUM_RANGE = re.compile(
    r"(初[一二三]|高[一二三]|[一二三四五六七八九])(?:年级)?\s*"
    r"(?:到|至|~|～|-|－)\s*"
    r"(初[一二三]|高[一二三]|[一二三四五六七八九])(?:年级)?")
_ENUM_RUN = re.compile(r"[一二三四五六七八九]{2,}年级")

# 「七年级/八年级/九年级」与「初一/初二/初三」同档（ADR-0053 边界）：此前只认初一
# 这类写法，学校普遍写七年级的地方整条识别不到。
_GRADE7_9 = {"七": "初一", "八": "初二", "九": "初三"}

_CN_SEQ = "一二三四五六"

# 「三到六岁」「三到六个月」是岁数/月龄，不是年级（ADR-0053 边界）：范围命中后
# 紧跟这些量词一律不认。实测把「三到六岁的孩子怎么启蒙」判成小学三、六年级，
# answer_note 会写「本题问的是小学」——学段、检索目标、作答口径全跟着错。
_RANGE_UNIT = re.compile(r"^(?:个月|月|岁|天|周|星期|年|小时|分钟|课时|单元|篇|公里)")
# 「老二/老大」是多孩子指代（ADR-0042），不是同一档年级的列举。
_MULTI_KID = re.compile(r"老[一二三四五]|老大")


def _multi_kid(text, start):
    """列举片段前面是不是「老二/老大」这类称谓。

    切片必须带上触发字符本身（m.start()）——「老二、五年级」的匹配从「二」开始，
    只切 [start-2:start] 拿到的是「老」，永远匹配不到「老二」（ADR-0053 边界实测）。

    窗口要给足 6 个字：「老大、五年级」「老二今年上五年级」里称谓与年级隔着
    「大」「今年上」，窗口只有 2 个字时守卫失效，会把「二、五年级」当成列举，
    得出「二～五年级」的错误口径（2026-12-07 golden 实测）。
    """
    return bool(_MULTI_KID.search((text or "")[max(0, start - 6):start + 1]))


def _grade_tok(tok):
    """列举元素 → 规范年级写法；认不出返回空。

    裸数字「三」→ 三年级（小学档）；「七/八/九」→ 初一/初二/初三；
    「初一二三」「高一二三」原样（补「年级」后缀由调用方决定，这里保留短写法）。
    """
    tok = (tok or "").strip()
    if not tok:
        return ""
    if re.fullmatch(r"[初高][一二三]", tok):
        return tok
    if tok in _GRADE7_9:
        return _GRADE7_9[tok]
    if tok in "一二三四五六":
        return tok
    return ""


def _full_grade(g):
    """规范写法补全：小学档裸数字「三」→「三年级」；初高中档「初一」原样。"""
    g = (g or "").strip()
    if g in "一二三四五六":
        return "%s年级" % g
    return g


# 「小学三年级」「初中二年级」「高中一年级」：学段词紧邻年级（ADR-0053 边界）。
# 「小学三年级语文怎么规划」在档案高二下原来返回空 → plan_target 掉回档案高二，
# 检索成高二教材：问题问的是小学，检索目标却按档案，这类口子必须堵。
_SPAN_GRADE = re.compile(r"(小学|初中|高中)\s*((?:初[一二三]|高[一二三]|[一二三四五六七八九])年级?)")


def _enum_grades(text):
    """列举式年级 → (原文片段, [规范年级写法...])；不是列举返回 None。

    三种形态统一归一（ADR-0052/0053）：顿号/和列举「三、四、五、六年级」「初一、初二」
    「七、八年级」、范围「三到六年级」「初一到初三」、连写「三四五年级」。
    规范写法：小学档「三年级」…，初高中档「初一」「高二」。
    """
    text = text or ""
    m = _ENUM_DUN_ANY.search(text)
    if m:
        if _multi_kid(text, m.start()):
            return None                                # 「老二、五年级」交回裁决
        frag = m.group(0)
        toks = [t for t in re.findall(r"初[一二三]|高[一二三]|[一二三四五六七八九]", frag)]
        grades = [g for g in (_grade_tok(t) for t in toks) if g]
        # 必须至少跨两档才算列举（「三、四年级」是列举，「三年级」不是）
        if len(grades) < 2:
            return None
        return frag, [_full_grade(g) for g in grades]
    m = _ENUM_RANGE.search(text)
    if m:
        if _multi_kid(text, m.start()):
            return None
        frag = m.group(0)
        # ①量词跟着 = 岁数/月龄，不是年级（「三到六岁」「三到六个月」）
        if _RANGE_UNIT.search(text[m.end():m.end() + 3]):
            return None
        a, b = _grade_tok(m.group(1)), _grade_tok(m.group(2))
        if not (a and b):
            return None
        # ②必须是年级语境，三选一：片段含「年级」、两侧都是「初一…高三」、
        # 前面紧邻学段词（「小学三到六」）。都没有就是裸数字范围，不认。
        if not ("年级" in frag
                or (re.fullmatch(r"[初高][一二三]", a) and re.fullmatch(r"[初高][一二三]", b))
                or re.search(r"(?:小学|初中|高中)\s*$", text[:m.start()])):
            return None
        return frag, [_full_grade(a), _full_grade(b)]
    m = _ENUM_RUN.search(text)
    if m:
        if _multi_kid(text, m.start()):
            return None
        frag = m.group(0)
        digits = list(frag[:-2])                       # 「三四五年级」→ [三,四,五]
        idx = [_CN_SEQ.find(d) for d in digits]
        # 连写列举天然连续递增（三四五、五六）；「二五」这种跳写不是列举——
        # 实测「孩子三年级，老二五年级」被「二五年级」误抓，交给②单年级分支。
        if not all(b - a == 1 for a, b in zip(idx, idx[1:])):
            return None
        return frag, [_full_grade(_grade_tok(d)) for d in digits]
    return None


def question_span(text, child=None):
    """这道题在问哪个学段/年级段（ADR-0052）。

    与 explicit_grade 职责分开：explicit_grade 管「这句话是否在说明自家孩子**现在**
    的年级」（决定改不改档案口径）；本函数管「这道题按哪个学段作答/检索教材」。
    两者结论可以相反：家长问「小学三、四、五、六年级怎么规划」，explicit_grade
    判列举返回 None（不改档案，对的），本函数要返回「小学」（这题就按小学答）。

    用户拍板的两条边界：
    - 列举优先：列举就是在问学段路径，直接按列举，档案不掺和；
    - 单提一个年级且跨档案学段（档案高二、问「三年级怎么补」）：有歧义，返回空，
      交给 ADR-0042 冲突裁决问「按哪个算」，这里不擅自定学段。

    返回 {"span": 学段, "grades": [年级写法...], "text": 命中的原文片段}；
    识别不到一律返回空字段，调用方回退档案口径。
    """
    text = (text or "").strip()
    empty = {"span": "", "grades": [], "text": ""}
    if not text:
        return empty
    # ① 列举优先
    enum = _enum_grades(text)
    if enum:
        frag, grades = enum
        spans = grade_spans(text)
        if spans:
            span = _span_key(spans[0])
        else:
            # 裸列举（「三、四、五、六年级」）按首项的学段：三～六 → 小学；
            # 「初一到初三」→ 初中；「高一到高三」→ 高中。
            span = _grade_span(grades[0] if grades else "") or _span_key("小学")
        return {"span": span, "grades": grades, "text": frag}
    # ② 学段词 + 单年级（「小学三年级」「初中二年级」）：学段已明确，直接认
    # ADR-0053 边界修补——此前落进 ③ 只拿到学段、或落进 ② 的跨学段判断返回空，
    # 「小学三年级语文怎么规划」在档案高二下被判成空、plan_target 掉回档案。
    sg = _SPAN_GRADE.search(text)
    if sg:
        span = _span_key(sg.group(1))
        digits = re.findall(r"[一二三四五六七八九]", sg.group(2))
        grades = []
        if digits:
            d = digits[0]
            if span == "高中":
                grades = ["高%s" % d] if d in "一二三" else []
            elif span == "初中":
                # 「初中二年级」→ 初二；「初中七年级」→ 初一
                grades = [(_GRADE7_9.get(d) or "初%s" % d)] if d in "一二三七八九" else []
                grades = [g for g in grades if re.fullmatch(r"初[一二三]", g)]
            else:
                grades = ["%s年级" % d] if d in "一二三四五六" else []
        return {"span": span, "grades": grades, "text": sg.group(0)}
    # ③ 单个年级词（不是列举）
    runs = seq_grades(text)
    if runs:
        _, src, span = runs[0]
        span = _span_key(span)
        mine_span = _span_key(_grade_span((child or {}).get("grade") or ""))
        # 多孩子场景（「老二、五年级」「老大、五年级」）例外：列举守卫已经把这段
        # 拆掉了，说明这里的年级是家长在给某个孩子单独说明，跨学段也算——
        # 否则答案会对着一问就问「五年级」的家长讲高二（2026-12-07 golden 实测）。
        if span and mine_span and span != mine_span and not _multi_kid(text, text.find(src)):
            return empty          # 跨学段单提：留给 ADR-0042 裁决
        return {"span": span, "grades": [src], "text": src}
    # ④ 只提了学段词（「小学语文怎么规划」）
    spans = grade_spans(text)
    if spans:
        return {"span": _span_key(spans[0]), "grades": [], "text": spans[0]}
    return empty


def plan_target(text, child=None):
    """这题该按哪个年级作答与检索（ADR-0053/0055）。

    一条铁律（ADR-0056）：**作答口径与检索目标必须是同一个年级**。家长说
    「我的孩子现在三年级寒假…」，答案开头写「按您说的三年级算」，检索却发
    「高二 语文 寒假…」——检回来的全是高二内容，模型又被禁止挪用，只能退回
    换个年级也成立的通用框架。所以本函数先问 explicit_grade（它的结论决定
    作答口径），再退到列举/学段词，最后才用档案。

    `src` 三态：
    - "question"：家长明确说了年级（含跨档案学段的单年级——explicit_grade 判
      conflict:X 的那类，按 ADR-0056 家长拍板「按家长这次说的年级答」），
      或问题里写了学段/年级段；档案不掺和；
    - "profile"：问题完全没提年级，按档案年级作答与检索；
    - ""：两边都认不出，链上按无目标降级（DP-04）。
    """
    text = text or ""
    # ① 家长明确说了自家孩子的年级（explicit_grade 是作答口径的权威判定）：
    # 含 "conflict:三年级" 这种跨档案学段的写法——口径按家长说的算，检索也必须跟。
    eg = explicit_grade(text, child)
    if eg:
        g = eg[len("conflict:"):] if eg.startswith("conflict:") else eg
        span = _span_key(_grade_span(g))
        if span:
            return {"span": span, "grades": [g], "text": g, "src": "question"}
    # ② 列举 / 学段词（「小学三、四、五、六年级」「小学三年级」）
    q = question_span(text, child)
    if q.get("span"):
        return {"span": q["span"], "grades": q.get("grades") or [],
                "text": q.get("text") or "", "src": "question"}
    # ③ 档案
    g = str((child or {}).get("grade") or "").strip()
    span = _span_key(_grade_span(g))
    if span:
        return {"span": span, "grades": [g] if g else [], "text": "", "src": "profile"}
    return {"span": "", "grades": [], "text": "", "src": ""}


def grade_key(g):
    """年级比较用的序号：幼儿园小/中/大班 = -1，一年级 = 0 … 高三 = 11。认不出返回 None。"""
    g = (g or "").strip()
    if not g:
        return None
    if g in KINDER_SEQ:
        return -1
    if g in GRADE_SEQ:
        return GRADE_SEQ.index(g)
    m = re.match(r"^(?:小学)?([一二三四五六1-6])年级$", g)
    if m:
        return int(_CN_NUM.get(m.group(1), m.group(1))) - 1
    m = re.match(r"^初中([一二三123])年级?$", g)
    if m:
        return 5 + int(_CN_NUM.get(m.group(1), m.group(1)))
    m = re.match(r"^高中([一二三123])年级?$", g)
    if m:
        return 8 + int(_CN_NUM.get(m.group(1), m.group(1)))
    return None


def grade_spans(text):
    """原文里出现过的学段（小学/初中/高中/幼儿园…），用来说明「列举的是哪一档」。"""
    return [m.group(0) for m in _GRADE_SPAN.finditer(text or "")]


_GRADE_COMPARE = re.compile(r"^(?:要|需要|该|得|就|已经|基础|阶段打好|打好|学的时候|时)")


def stage_conflict(text, current):
    """这是不是「家长在问另一个学段的题」（ADR-0046 扩展）。

    一句话只说了学段、没点年级（「小学阶段怎么培养阅读习惯」），而档案里的孩子
    在另一个学段——按 ADR-0042 的口径这不算「明确提出自家孩子现在几年级」，
    但不能因此就静默按档案（高二）答一道小学的题：这正是「与档案不一致」，
    要按冲突破例问一次，确认后整场沿用（规则与年级冲突完全相同）。

    只有一种情况不算冲突：同时提到了档案那个学段（拿它当参照，如「想考好大学，
    初中要打好什么基础」）。其余返回那句话里提到的另一个学段。
    """
    text = text or ""
    cur = _grade_span(current)
    if not cur or explicit_grade(text, {}):
        return ""  # 档案学段认不出，或原话已明确点了年级（年级那条路自己会处理）
    keys = []
    for s in grade_spans(text):
        k = _span_key(s)
        if k and k not in keys:
            keys.append(k)
    if cur in keys:
        return ""
    # 只认「拿这个学段当话题」的那种说法：后面跟着「要/该/得/打好…」的是参照
    # （「想考好大学，初中要打好什么基础」），不是家长在问那个学段
    out = []
    for m in _GRADE_SPAN.finditer(text):
        k = _span_key(m.group(0))
        if not k or k == cur or k in out:
            continue
        if _GRADE_COMPARE.match(text[m.end():]):
            continue
        # 「小学三、四、五、六年级」「小学一、二年级」这种是拿学段当统称、
        # 后面接一串年级 —— 是列举（ADR-0042），不是「这次就问小学」，
        # 个别低年级学生家长也在用，不能据此弹冲突
        if re.match(r"^[一二三四五六]{1,2}[、，,/和与及一二三四五六年级]{0,10}$|[一二三四五六]年级",
                    text[m.end():m.end() + 8]):
            continue
        out.append(k)
    if len(out) != 1:
        return ""  # 一个都没提、或一口气提了两个（「小学和初中阶段怎么规划」）就问不清
    return out[0]


def _in_sequence(text, i):
    """这个年级词是不是列表里的一项：「三、四年级」「三四年级」「三四五年级」。"""
    if i <= 0:
        return False
    if text[i - 1] in "、,，/和与及~" or text[i - 1] in "一二三四五六七八九":
        return True
    head = text[:i].rstrip()
    if head == "我":
        return False
    return head[-1:] in "一二三四五六七八九" and len(head) > 1


def explicit_grade(text, child):
    """这句话**明确提出**了自家孩子现在的年级吗？没有就返回 None（调用方回落到档案）。

    child 是档案，只用来处理「一句话里出现两个年级」的情形：认那个带自家锚点、
    而且确实在说自家孩子的；认不出来（比如「孩子现在三年级，老二五年级」)返回 None，
    留给模型兜底或直接用档案。
    """
    text = text or ""
    runs = seq_grades(text)
    if not runs:
        return None
    mine = grade_key((child or {}).get("grade"))
    mine_span = _span_key(_grade_span((child or {}).get("grade") or ""))
    states = []
    for i, src, span in runs:
        window = text[max(0, i - 12):i]
        anchored = i == 0 or (i > 0 and text[i - 1] in _SEP) or bool(_GRADE_SELF.search(window))
        lead_topic = bool(_LEAD_TOPIC.match(text)) and not anchored
        if _GRADE_OTHER.search(window) or _GRADE_PAST.search(window):
            st = "other"
        elif _in_sequence(text, i):
            st = "seq"
        elif _MULTI_CHILD.match(text[len(src) + i:]) and not _SELF_NOUN.search(window[-6:]):
            # 「孩子三年级，老二五年级」——年级词后面紧跟老二/老大，说的不是档案里那个孩子
            st = "other"
        elif _BOUND.match(text[i + len(src):]) and not _SELF_NOUN.search(window[-6:]):
            # 「三年级的内容孩子都跟不上」——说的是课本，不是孩子
            st = "other"
        elif _EXPLICIT_CROSS.match(src):
            st = "bare" if lead_topic else "self"
        elif anchored:
            st = "self"
        else:
            # 开头就说的「五年级数学怎么补」「初二数学考 70 分」算在说孩子，但学段对不上档案时
            # 只是「可能换了孩子」——由下面的跨学段分支挂起裁决，不直接改口径。
            st = "self" if (anchored and not lead_topic) else "bare"
        states.append((src, st, _span_key(span)))
    if len(states) == 1:
        # 只有一个年级词：列举/泛指/说别人/描述课本 → 不认；其余认（「三年级开始学奥数合适吗」）。
        # 学段对不上档案的（档案三年级说「初二数学考 70 分」）：认，但挂起，交给家长裁决。
        src, st, span = states[0]
        src_at = text.find(src)
        if st in ("other", "seq", "bare"):
            return None
        if mine_span and span and span != mine_span:
            # 换个学段说（档案高二说「孩子现在五年级」或「五年级数学怎么补」）：这是家长在说
            # 另一个年级的孩子，认——但交给「档案 vs 本次」裁决（slots.judge_slots 只挂起、
            # 不直接改口径），别默默改掉档案。
            return "conflict:" + guess_grade(src)
        return guess_grade(src)
    cands = states
    if mine is not None:
        # 两个以上年级词，且档案有年级：先排除「换了个学段」的（档案三年级说「初二数学考 70 分」）。
        same_span = [s for s in states if s[2] and s[2] == mine_span]
        if same_span:
            cands = same_span
    if len(cands) >= 2:
        # 「孩子三年级，老二五年级」：先只留带自家锚点的；还剩两个就按档案年级对号，
        # 再对不上又没说「老二/老大/两个」→ 认不出，交给模型兜底或直接用档案。
        live = [s for s in cands if s[1] != "other"]
        if live:
            cands = live
        narrowed = [s for s in live if s[1] == "self"]
        if narrowed:
            cands = narrowed
        if len(cands) >= 2:
            same = [s for s in cands if grade_key(guess_grade(s[0])) == mine]
            if len(same) == 1:
                cands = same
            elif not _DEICTIC.search(text):
                return None
    src, st, _ = cands[0]
    if st in ("other", "seq"):
        return None
    got = guess_grade(src)
    if not got:
        return None
    return got if _span_key(_grade_span(got)) == _span_key(_grade_span(src)) else None


_GRADE_SYS = (
    "你在判断家长这句话有没有明确说出「自家孩子现在读几年级」。\n"
    "规则：\n"
    "1. 只有明确指向自家孩子（孩子/娃/儿子/女儿/我家/我儿子…）、且说的是现在的年级，才算说出。\n"
    "2. 列举多个年级（三四年级、一二年级、各年级）、泛指课程或课本（三年级的内容）、说别人家孩子、"
    "说以前或将来、说老二老大等另一个孩子——都不算说出自家孩子的年级。\n"
    "3. 只输出 JSON：{\"grade\": \"四年级\"} 或 {\"grade\": null}。年级用"
    "「幼儿园小班/中班/大班、一年级…六年级、初中一年级…初中三年级、高中一年级…高中三年级」这些写法。"
)


def grade_from_model(question, child, cfg, timeout=None):
    """代码认不出「这句话报的是不是自家孩子」时才调模型（ADR-0042 方案②）。

    explicit_grade 是确定性的主干：一句一个年级词、或带自家锚点的，代码直接判死，不调模型。
    只有「一句话里出现两个以上年级、又分不清哪个是自家孩子」这类罕见情形才走到这里；
    失败/超时/不合法一律返回 None，调用方回落到档案，绝不阻塞主流程。
    """
    from core.llm import _complete_with, _intent_model
    m = _intent_model(cfg or {})
    if not m:
        return None
    grade = ((child or {}).get("grade") or "").strip()
    user = "家长问题：%s" % (question or "").strip()
    if grade:
        user += "\n（档案里记录的年级，仅供参考，不要因为档案是这个就照抄：%s）" % grade
    try:
        out = _complete_with(m, [{"role": "system", "content": _GRADE_SYS},
                                 {"role": "user", "content": user}],
                             max_tokens=m.get("max_tokens") or 1600, temperature=0,
                             timeout=timeout or m.get("timeout"))
    except Exception as exc:
        LOG.warning("[G-16] 年级兜底模型调用失败（%s）：%s", m.get("model"), str(exc)[:120])
        return None
    obj = None
    try:
        text = (out or "").strip()
        if text.startswith("```"):
            text = text.strip("`").replace("json", "", 1).strip()
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            obj = json.loads(text[start:end + 1])
    except Exception:
        obj = None
    if not isinstance(obj, dict):
        LOG.warning("[G-16] 年级兜底模型输出不是合法 JSON：%r", (out or "")[:90])
        return None
    val = obj.get("grade")
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    got = norm_grade(str(val).strip())
    if not got:
        LOG.warning("[G-16] 年级兜底模型给出认不出的年级：%r", val)
        return None
    return got


def _span_key(name):
    """学段口径统一：一年级…六年级和「小学」同档，初/高/幼儿园各自一档。"""
    if name in ("小学", "学前"):
        return "小学"
    if name == "初中":
        return "初中"
    if name == "高中":
        return "高中"
    if name == "幼儿园":
        return "幼儿园"
    return ""


def _grade_span(g):
    """年级写法 → 学段（小学/初中/高中/幼儿园）。认不出返回空串，比较时按「不同档」处理。"""
    g = (g or "").strip()
    if not g:
        return ""
    if g.startswith("幼儿园"):
        return "幼儿园"
    if g.startswith("初中") or re.match(r"^(?:初|七|八|九|初中阶段|初中段)", g):
        return "初中"
    if g.startswith("小学") or re.match(r"^(?:[一二三四五六1-6]年级|[一二三四五六]|小学阶段|小学段)$", g):
        return "小学"
    if g.startswith("高中") or re.match(r"^(?:高|[七八九]年级|[七八九]$|高中阶段|高中段)", g):
        return "高中"
    return ""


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


_DISTRICTS = {"mtime": -1, "names": ()}


def district_names():
    """区县表（data/districts.json）。按 mtime 热加载，改表不用重启。"""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "districts.json")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return _DISTRICTS["names"]
    if mt != _DISTRICTS["mtime"]:
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            names = raw.get("names") if isinstance(raw, dict) else raw
            names = tuple(n for n in (names or []) if n and n not in DISTRICT_STOP)
        except (OSError, ValueError):
            return _DISTRICTS["names"]
        _DISTRICTS["names"] = names
        _DISTRICTS["mtime"] = mt
    return _DISTRICTS["names"]


def find_district(text):
    """在问题里找区县名：查字典，取最早出现的一个；找不到返回 None。

    原来是「最多 8 个汉字 + 区/县，剥掉城市前缀，再取末两字」猜名字，实测
    把「浦东新区」截成「东新区」，又把「大湾区」「贫困县」当成区县，跟档案
    比出假冲突（2026-11-24）。现在只认 data/districts.json 里的正式区县名，
    表里没有的一律不报——漏了由问诊侧模型兜底，误报却会让第一句问诊岔去问
    「按哪个算」。
    """
    text = text or ""
    hit, pos = None, -1
    for name in district_names():
        i = text.find(name)
        if i < 0:
            continue
        # 取最早出现的那个；同一位置取更长的（「城东区」压过「东区」）
        if hit is None or i < pos or (i == pos and len(name) > len(hit)):
            hit, pos = name, i
    return hit


def detect_updates(question, child, decided=""):
    """找出「本次提问与档案不一致」的字段。只报告，不写入。

    原来这里是直接写回档案的（注释还写着「以本次为准」），结果是家长问一句
    「现在高二了」就把三年级的档案改成高二，后续所有推算跟着错。
    写入权限见 WRITE_POLICY：问题里提到的一律不落档，只作本轮事实。
    """
    out = []
    # 用 explicit_grade 而不是 self_grade：只有「明确提出自家孩子现在几年级」才算冲突，
    # 「三四年级怎么学」「初二数学考不好」都不该弹出「档案 VS 本次」的追问（ADR-0042）。
    g = explicit_grade(question, child)
    old_g = (child.get("grade") or "").strip()
    # 本会话已确认的年级口径（ADR-0046）也算「现有口径」：口径定成小学后，
    # 家长再说「初中呢」是又换了个学段，得再问一次，不能拿档案高二去比
    # 而是静默按小学答。
    decided = (decided or "").strip()
    if decided and decided != old_g:
        old_g = decided
    # 档案本来就空时不叫冲突：家长是在补信息，不是跟档案打架。
    # 之前空档案也照样报「档案为「未填」，本次说「高一」」，追问里就冒出一条
    # 「档案里记的是「未填」，按哪个算」，纯噪音。
    if g and old_g and norm_grade(g) != norm_grade(old_g):
        out.append({"key": "grade", "label": "就读年级", "value": g,
                    "old": old_g, "from": "本次提问", "conflict": True})
    elif old_g:
        # 只提了另一个学段、没点年级（「小学阶段…」vs 档案高二）也是冲突（ADR-0046）
        st = stage_conflict(question, old_g)
        if st and norm_grade(st) != norm_grade(old_g):
            out.append({"key": "grade", "label": "就读年级", "value": st,
                        "old": old_g, "from": "本次提问", "conflict": True})
    d = find_district(question)
    if d:
        old_raw = (child.get("district") or "").strip()
        # 档案里可能存的是「北京市海淀区」，先归成字典里的正式名再比
        old_d = find_district(old_raw) or clean_district(old_raw)
        if old_d and d != old_d:
            out.append({"key": "district", "label": "区 / 县", "value": d,
                        "old": old_d, "from": "本次提问", "conflict": True})
    return out


def norm_region(v):
    """「目标国家或地区」补中国前缀：香港/澳门/台湾 → 中国香港/中国澳门/中国台湾。

    只归一以「/」分隔的短项，不碰「香港中文大学」这类校名。
    """
    parts = [p.strip() for p in (v or "").split("/") if p.strip()]
    return " / ".join(("中国" + p) if p in ("香港", "澳门", "台湾") else p for p in parts)


def profile_line(child):
    """给分类模型看的档案摘要：原则二（冲突核对）的输入，一行塞下全部关键字段。

    只放模型核对冲突用得上的决策字段，不放推算出来的东西（距高考年数
    代码已算好喂给生成侧，这里再给一遍只会诱导模型自己算年份）。
    """
    if not child:
        return "（未建档案）"
    parts = []
    if child.get("grade"):
        parts.append("年级=%s" % child["grade"])
    loc = loc_of(child)
    if loc:
        parts.append("区县=%s" % loc)
    it = child.get("intention") or {}
    inv = (it.get("invest") or "").strip()
    if inv:
        parts.append("预算=%s" % inv)
    ctry = (it.get("country") or "").strip()
    if ctry:
        parts.append("目标地区=%s" % ctry)
    # 没有有效字段就返回空串，不返回「（关键字段均未填）」。
    # 模型看到「未填」会当成一个值去核对，编出「档案里记的是「未填」，按哪个算」
    # 这种纯噪音追问——空档案就不该有摘要段。
    return "；".join(parts)


def expert_line(agent):
    """本领域常见关注面。

    它只是帮模型建树时知道这个领域通常卡在哪，**不是必问清单**。
    早先的写法是「专家关注项：target_year（您关心的是哪一年的入学）」，模型会
    原样当成待填字段问出来，于是政策题第一问永远是「哪年入学」、学科题永远是
    「具体表现 / 持续多久」——和「建树再定前沿」是两套来源，必然打架。
    """
    slots = (agent or {}).get("slots") or []
    lines = []
    for s in slots:
        if not s.get("key"):
            continue
        # 只给「关心什么」，不给「必填」和选项菜单：给了就变回表单，
        # 模型会照着菜单问「2026 还是 2027 年入学」。
        lines.append("%s（%s）" % (s["key"], s.get("label") or ""))
    if not lines:
        return ""
    return ("本领域常见关注面（不是必问清单，只有它真的会改变答案时才进决策树；"
            "能按默认口径填的、档案里有的，一律不问）：%s" % "；".join(lines))
