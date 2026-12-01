# -*- coding: utf-8 -*-
"""孩子档案的解析：年级归一化、时间轴折算、区县抽取、档案冲突检测。

所有「从档案/原话推出事实」的算术都集中在这里，
模型不该自己拿年级减高考年份，也不该自己判断两个年级写法是否等价。
"""
import json
import os
import re
import time

_CN_NUM = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6"}


_NUM_CN = {"1": "一", "2": "二", "3": "三"}


# 幼儿园三档放最前，但年级序号仍以「一年级」为 0（幼儿园大班 = -1）：
# 这样 gaokao_year / timeline_facts / derived_slot_value 里的 12-i 公式一个字都不用改。
KINDER_SEQ = ["幼儿园小班", "幼儿园中班", "幼儿园大班"]


GRADE_SEQ = KINDER_SEQ + ["一年级", "二年级", "三年级", "四年级", "五年级", "六年级",
                          "初一", "初二", "初三", "高一", "高二", "高三"]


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


def detect_updates(question, child):
    """找出「本次提问与档案不一致」的字段。只报告，不写入。

    原来这里是直接写回档案的（注释还写着「以本次为准」），结果是家长问一句
    「现在高二了」就把三年级的档案改成高二，后续所有推算跟着错。
    写入权限见 WRITE_POLICY：问题里提到的一律不落档，只作本轮事实。
    """
    out = []
    g = self_grade(question)
    old_g = (child.get("grade") or "").strip()
    # 档案本来就空时不叫冲突：家长是在补信息，不是跟档案打架。
    # 之前空档案也照样报「档案为「未填」，本次说「高一」」，追问里就冒出一条
    # 「档案里记的是「未填」，按哪个算」，纯噪音。
    if g and old_g and norm_grade(g) != norm_grade(old_g):
        out.append({"key": "grade", "label": "就读年级", "value": g,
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
