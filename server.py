# -*- coding: utf-8 -*-
"""成长罗盘 · 高中选科规划助手 —— 本地中转服务（入口层）。

这个文件只做三件事：静态托管、HTTP 路由、把一次请求依次交给四层。
业务全部在别处：

    layers/intake/    问诊：意图判定、槽位、追问、档案冲突
    layers/dispatch.py 调度：由意图决定谁来回答
    plugins/<id>/     功能：一个功能官一个目录，加目录即上线
    layers/compose/   合成：回答骨架、提示词拼装、报告

改业务不要改这里。这里只剩路由表和 SSE 收发。
"""
import ipaddress
import json
import os
from concurrent.futures import ThreadPoolExecutor
import subprocess
import re
import socket
import sys
import time
import threading
import webbrowser
import urllib.error
import urllib.request
from urllib.parse import urlparse
import uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import qclog

from core.child import (child_brief, current_grade, detect_updates, explicit_grade,
                        explicit_province as child_explicit_province, grade_idx, loc_of, norm_grade,
                        norm_region, plan_target, province_mode, question_mode, question_span,
                        school_year, stamp_grade_anchor, with_current_grade)
from core.config import (CONFIG_PATH, DATA, FAST, MIME, PROFILE_PATH, ROOT,
                         SESSION_PATH, ensure_config, load_config)
from core.llm import (LLM_STATE, _complete_with, llm_candidates, llm_complete,
                      llm_ready, llm_stream_iter)
from core.plugins import load_experts
from core.store import active_child, read_json, write_json
from layers.compose.mock import mock_answer
from layers.compose.prompt import build_messages
from layers.compose.report import (build_report_consult, build_report_direct, career_chain_section,
                                   insert_school_block, plan_report, report_cfg, school_section)
from layers.compose import split as compose_split
from layers.dispatch import route_agent, route_agent_ex
from layers.intake import consult
from layers.intake import split as split_judge
from layers.intake.conditions import checklist_from_model, condition_mode
from layers.intake.intent import (ask_next, detect_intent, intent_postcheck,
                                  set_length_policy, set_opening_gate)
from core import accounts, adminview, opsview, refcheck, safety
from core import answer_gate
from core import curriculum as curriculum_map
from core import dsh_planner, plan_brief, plan_check, plan_pipeline, plan_queries
from core import websearch
from layers.intake.slots import (_apply_conflict, ask_conflict, clean_conflict_value,
                                 derived_slot_value, judge_slots, plan_clarify, session_grade)
from layers import occupation
# ADR-0064：answer_hint / cached_evidence / rerank 随「追问轮复用首轮证据」一并退役——
# 每轮都按当前（还原后的）问题独立完整检索，不再跨问题复用缓存与规则重排。
from layers.rag import (DISCLAIMER_TEXT, disclaimer_for, open_bridge, put_evidence,
                        rag_search, validity_gate)

LOG = qclog.get("app")
refcheck.LOG = LOG  # 后验模块只订阅同一个 logger，不自己建

_LINK_CITE_RE = re.compile(r"\[(\d{1,2})\]")

# ADR-0069：「本地资料够不够用」由挑证模型判（pick.province_ok），不再用数段数的
# 代码规则。原 LOCAL_ENOUGH_N=6 只看段数、不看这些段讲的是哪个省——问广东时 12 段
# 资料里 9 段的官方出处是「北京市招生工作规定」，代码规则判「够」，家长看到的却是
# 北京的依据（2026-12-08 用户质疑）。

# 正文里的 Markdown 链接（模型自己写出来的）。ADR-0062：白名单制——只有本轮证据
# 里真实存在的官方 links 才允许出现在正文，其余整条删除。
# 起因（2026-12-08 实测）：桥接挂掉走 mock 兜底、模型没资料硬答北京高考，
# 还模仿代码追加的「政策原文（可点开核对）」格式**自造**了一条 gaokao.cn 的
# 假链接（该域不是官方域、也不在任何 evidence 里）——家长点开以为是官方出处。
# 提示词只约束了「只有官方才附链接」，没约束「不许自己编网址」，模型就编了。
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
# 裸 URL：模型有时不写 Markdown 外壳、直接甩网址。白名单外的整条删。
_BARE_URL_RE = re.compile(r"(?<!\]\()https?://[^\s)\]，。；]+")
# 模型越权模仿的「政策原文」段（含分隔线与其后的列表项），剥完链接后为空则整段删
_FAKE_SECTION_RE = re.compile(
    r"\n*\s*---\s*\n+\s*\*\*政策原文（可点开核对）\*\*[^\n]*\n(?:[^\n]+\n)*", re.M)


class LinkGuard:
    """流式链接守卫（ADR-0062）：边收边剥掉不在官方白名单里的链接。

    流式撤不回已推的内容，所以必须在推送前拦。链接不会跨行，按行缓冲即可：
    缓冲里没有 "http" 就立刻整块推出（零延迟）；含 "http" 时等这一行结束再
    清洗（最多延迟一行，家长无感）。
    """

    def __init__(self, evidence):
        self.evidence = evidence or []
        self.buf = ""

    def feed(self, piece):
        if not piece:
            return ""
        self.buf += piece
        if "http" not in self.buf:
            out, self.buf = self.buf, ""
            return out
        i = self.buf.rfind("\n")
        if i < 0:
            return ""          # 含链接的半行，等换行
        head, self.buf = self.buf[:i + 1], self.buf[i + 1:]
        return self._clean(head)

    def flush(self):
        out, self.buf = self.buf, ""
        return self._clean(out) if out else ""

    def _clean(self, chunk):
        cleaned, n = sanitize_links(chunk, self.evidence)
        if n:
            LOG.warning("[ADR-0062] 正文自造链接已剥除 %d 条（不在本轮官方证据白名单）", n)
        return cleaned


class OpenTrim:
    """首句断句闸门（ADR-0076 首句口径的代码兜底）。

    提示词要求「两个对等分叉各自成句」，模型仍常用逗号连成一句（2026-12-16
    实测 40 字线命中率约五成）。这里在首句写完那一刻，把超长首句按最靠后的
    逗号/分号断成两句：只插一个句号，不删字、不改义。表格、列表、代码块等
    结构起笔不参与；没配 opening_max 的题型直接透传。
    """
    # 数字不是列表标记：年份/日期/分数开头的首句是普通正文（2028年…）。
    _SKIP = "#|-*>`"
    # 断点后若紧跟这些词，说明后半句是前半句的续说/列举（「…组合：首选物理，再从…
    # 里选 2 门」），在此插句号会切出半句（2026-12-16 实测出现过
    # 「…有 6 种选科组合：首选物理。」这种截断）。宁可不断，交给 G-12 告警。
    _CONT = ("再", "然后", "接着", "即", "也就是", "以及", "包括", "如下",
             "分别", "分为", "首选", "其一", "其二", "另", "同时", "并且",
             "而且", "或者", "还", "可", "能", "是")

    def __init__(self, limit, rid=""):
        self.limit = int(limit or 0)
        self.rid = rid
        self.buf = ""
        self.done = self.limit <= 0
        self.fired = False

    @staticmethod
    def _struct_state(head):
        """True=真结构块（标题/列表/引用/围栏/加粗）跳过；None=前缀未收全，等待。"""
        if not head:
            return None
        if head.startswith("**") or re.match(r"^#{1,6}\s", head) or head.startswith("```"):
            return True
        if re.match(r"^[-*+>]\s", head):
            return True
        if re.match(r"^\d+[.、)）]\s", head):
            return True
        if re.fullmatch(r"#{1,6}|[-*+>]|`{1,2}|\d+[.、)）]?", head):
            return None
        return False

    def feed(self, piece):
        if self.done or not piece:
            return piece or ""
        self.buf += piece
        head = self.buf.lstrip()
        _st = self._struct_state(head)
        if _st is True:
            out, self.buf, self.done = self.buf, "", True
            return out
        if _st is None and len(head) < 8:
            return ""
        m = re.search(r"[。！？\n]", self.buf)
        if not m and len(self.buf) <= self.limit * 3:
            return ""
        text = self.buf
        self.buf, self.done = "", True
        return self._split(text)

    def _split(self, text):
        m = re.search(r"[。！？\n]", text)
        if not m:
            return text
        s = text[:m.start()]
        if len(s.strip()) <= self.limit:
            return text
        best = -1
        for mm in re.finditer(r"[，；]", s):
            if not (12 <= mm.start() <= self.limit):
                continue
            # 「不是 A，而是 B」是一个整体句式，中间插句号会把破立结构拆成两个病句
            if "不是" in s[:mm.start()] and "而是" in s[mm.start():]:
                continue
            left, right = s[:mm.start()].rstrip(), s[mm.start() + 1:].lstrip()
            # 冒号/破折号后是列举或定义的起头，断开等于把冒号悬空
            if left.endswith(("：", ":", "——", "、")) or not right:
                continue
            # 后半句是续说（再从…、分别是…、以及…），不是对等分叉
            if right.startswith(self._CONT):
                continue
            best = mm.start()
        if best < 0:
            return text
        self.fired = True
        LOG.warning("[%s] G-12 首句断句 | %d 字→%d 字 | 在「%s」后改句号",
                    self.rid, len(s.strip()), best,
                    s[max(0, best - 6):best])
        return s[:best] + "。" + s[best + 1:] + text[m.start():]

    def flush(self):
        if not self.buf:
            return ""
        out, self.buf, self.done = self.buf, "", True
        return out


def sanitize_links(text, evidence):
    """删掉正文里不在本轮证据官方白名单中的链接（保留标题文字）。

    白名单 = 本轮 evidence 里所有 links[].url（ADR-0057 已保证只有官方域才有
    links）+ 它们的域名根（同一官方站点下的其它页面路径也放行，模型有时写
    「详见 xxx.gov.cn」的首页而不是完整路径）。
    只删链接外壳、保留标题文字：家长仍看到那句话，只是不能点。
    """
    body = text or ""
    if not body:
        return body, 0
    allowed_urls, allowed_hosts = set(), set()
    for e in evidence or []:
        for link in (e.get("links") or []):
            url = str(link.get("url") or "")
            if not url.startswith("http"):
                continue
            allowed_urls.add(url.rstrip("/"))
            try:
                from urllib.parse import urlparse
                host = (urlparse(url).hostname or "").lower()
                if host:
                    allowed_hosts.add(host)
            except Exception:
                pass
    dropped = []

    def _repl(m):
        label, url = m.group(1), m.group(2)
        if url.rstrip("/") in allowed_urls:
            return m.group(0)
        try:
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            host = ""
        # 同官方站点的其它路径也放行（不让模型因为少写一个路径就被剥链接）
        if host and any(host == h or host.endswith("." + h) or h.endswith("." + host)
                        for h in allowed_hosts):
            return m.group(0)
        dropped.append(url)
        return label  # 去掉链接外壳，保留文字

    out = _MD_LINK_RE.sub(_repl, body)

    # 裸 URL（不带 Markdown 外壳）同样按白名单处理：不在白名单的整条删掉。
    # (?<!\]\() 排除刚保留下来的 Markdown 链接里的 URL，避免重复处理。
    def _bare_repl(m):
        url = m.group(0)
        if url.rstrip("/") in allowed_urls:
            return m.group(0)
        try:
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            host = ""
        if host and any(host == h or host.endswith("." + h) or h.endswith("." + host)
                        for h in allowed_hosts):
            return m.group(0)
        dropped.append(url)
        return ""

    out = _BARE_URL_RE.sub(_bare_repl, out)

    # 「政策原文（可点开核对）」是**代码**追加清单专用标题（ADR-0057）。模型自己
    # 写这个标题 = 越权模仿输出格式（2026-12-08 北京题就是这么伪造出一条假链接）。
    # 剥完链接后若该段已无任何 URL，整段删掉——不留空标题给家长看。
    def _sec_repl(m):
        block = m.group(0)
        return block if "http" in block else ""

    out = _FAKE_SECTION_RE.sub(_sec_repl, out)

    # 模型自写的「政策原文」标题若下面没有可点链接，整段删掉，不留空标题给家长看。
    out = re.sub(r"\n*(?:---\s*\n+)?\s*\*\*政策原文[^\n]*\*\*[^\n]*\s*$", "", out)
    return out, len(dropped)

# 静态白名单（lan-share 01）：URL → 仓库内文件。整仓可下载是内网分享的泄密洞
# （/config.json 带密钥、/server.py、logs、data 全都 GET 得到），发链接前必须收紧。
# 新增静态页（如 /admin）在此登记；漏登记最多打不开页面，白名单漏放不会泄仓库。
_STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/app.js": "app.js",
    "/admin": "admin.html",
    # 省-市-区县三级表（2026-12-09 档案下拉用）：纯公开行政区划，无隐私无密钥。
    # 必须在这里登记——白名单之外一律 404，漏登记档案的省市下拉就是空的。
    "/data/pca.json": "data/pca.json",
    # 品牌 logo（2026-12-09）：图片本身无敏感信息，漏登记页面就是裂图。
    "/assets/logo96.png": "assets/logo96.png",
    "/assets/logo192.png": "assets/logo192.png",
    "/assets/logo-full.png": "assets/logo-full.png",
    "/assets/favicon.png": "assets/favicon.png",
}


def _link_host(url):
    """链接主机名（小写）；解析失败返回空串。"""
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return ""


def _profile_province_list(child):
    """档案省份归一（ADR-0075）：从 child.province 抽，供挂链过滤与联网兜底。

    没有档案省份返回空列表，维持旧口径（不过滤、不限定）。
    """
    return child_explicit_province(str((child or {}).get("province") or ""))


def append_official_links(text, evidence, question="", profile_province=None, agent_id=""):
    """正文没自带官方链接时，在末尾补一份「政策原文」清单。

    默认只列正文真正引用到的编号，不把检索结果全倒出来；模型已经写出链接的不重复列。
    提示词里要求过模型自己附链，但实测不稳（同一份资料有时写有时不写），
    所以这条由代码兜底，保证政策类回答一定能点到原文。

    ADR-0061：问题点名了省份时，地方性文件只挂点名的省——他省链接一律不挂。
    实测起因：问「河北省采用哪一种选科模式」，模型为对比档案省份引用了
    「北京市 2026 年招生规定」，兜底挂链把北京文件列进了「政策原文」清单，
    家长点开发现答非所问。判定口径：链接标题里抽得到省名 = 地方性文件，
    抽不到（「国发〔2014〕35号」这类部委文号）= 国家层面，放行。

    ADR-0082：问题点名了省份（任意选科问题：模式、赋分、志愿、选考要求…）
    时，官方页不再看正文引用——按证据补最多 3 条本省官方页。旧行为只看 cite，
    实测同一题两次回答一次只挂「国发〔2014〕35号」一条泛链接、一次挂 5 条
    （2026-12-08，154514/154554）——搜到的广东官方页没被正文点名就进不了清单。
    省份判定不写死：标题/文号点名该省，或域名命中 data/province_official.json
    的该省官方域；31 省同一套，他省域一律不补。
    """
    body = text or ""
    cited = {int(m) for m in _LINK_CITE_RE.findall(body)}
    explicit_provs = child_explicit_province(question)
    provs = explicit_provs
    if not provs and agent_id == "policy":
        # 升学政策入口=北京库（2026-12-18）：问题只点区名（「东城区幼升小」）不点省名时，
        # 省闸门按「点名北京」处理——否则 explicit_provs 为空 → 闸门整段跳过 →
        # 联网条目只要 tier=official（含他省 *.gov.cn）就能挂，踩 ADR-0061 红线。
        # 边界：家长明说他省（「上海幼升小」）以点名为准，本兜底只在零点名时生效。
        provs = ["北京"]
    if not provs:
        # ADR-0075：问题没点名省份时用档案省份兜底过滤。否则本地题（本校资源）
        # 会挂上他省考试院的官方链接，家长点开发现答非所问（2026-12-09 实测
        # 北京题挂湖南/河南文件）。档案也没有就维持旧口径（不过滤）。
        provs = list(profile_province or [])
    # ADR-0087：问题点名了选科模式时，政策原文只挂同制度的文件。
    # 实测起因：问「3+1+2 模式下首选物理还是历史」，问句没点名省份→按档案省份
    # （北京）过滤，bjeea.cn 命中北京官方域于是放行，把「北京市 2026 年招生工作
    # 规定」（3+3 口径）挂进清单，而正文刚说过「北京是 6 门自由选 3 门，拿北京
    # 攻略套 3+1+2 会判断错」——链接与结论互相打脸。标题/文号里没有模式词，
    # 只能靠省级制度归属判：先看标题省名，抽不到则看官方域属哪个省。
    q_mode = question_mode(question)

    def _mode_mismatch(label, url):
        """链接归到的省份全部是另一套制度 → 返回那个省名，否则返回 ""。"""
        if not q_mode:
            return ""
        lp = child_explicit_province(str(label or ""))
        if not lp:
            host = _link_host(url)
            lp = [p for p in websearch.province_official_map()
                  if websearch.domain_in_province(host, [p])]
        pms = [province_mode(p) for p in lp]
        pms = [m for m in pms if m]
        if pms and all(m != q_mode for m in pms):
            return lp[0]
        return ""
    rows, seen = [], set()
    for e in evidence or []:
        try:
            if int(e.get("id")) not in cited:
                continue
        except (TypeError, ValueError):
            continue
        # ADR-0058：联网条目只有官方域才当「政策原文」。学习计划/经验贴/文库资料
        # 即使被正文引用了，也不该在末尾挂一串可点链接。
        if e.get("web") and str(e.get("tier") or "") != "official":
            continue
        # 只取主源一条：chunk 的 src_list 里常挂着「等 N 份」的次要依据，
        # 全列出来会把体检、别校章程这类顺带引用的文件也算进政策原文，反而干扰核对。
        for link in (e.get("links") or [])[:1]:
            url = str(link.get("url") or "")
            if not url.startswith("http") or url in seen or url in body:
                continue
            label = link.get("no") or link.get("title") or e.get("org") or "官方原文"
            _mm = _mode_mismatch(label, url)
            if _mm:
                LOG.info("[L-04] 政策原文不挂 | %s 是 %s 口径，与本问题制度（%s）不符 | %s",
                         _mm, province_mode(_mm), q_mode, str(label)[:40])
                continue
            if provs:
                lp = child_explicit_province(label)
                # 链接标题属于另一省的地方文件：不挂。「北京和河北哪个 3+3」
                # 两省都点名时取并集，两省的都放行。
                if lp and not (set(lp) & set(provs)):
                    continue
                # ADR-0071：问某省时，链接必须能归到该省官方域或国家层面。
                # 旧规则「标题抽不到省名 = 国家层面」会把「京教计〔2018〕21号」
                # 放进上海回答（标题里没有"北京"）；院校站/媒体站又因 edu.cn
                # 整域算官方混进来。这里按域名归属兜底，判不出的宁可不挂。
                _host = _link_host(url)
                if not (websearch.is_national_domain(_host)
                        or websearch.domain_in_province(_host, provs)):
                    LOG.info("[L-02] 政策原文不挂 | %s 不属于 %s 官方域 | %s",
                             _host or url[:60], "、".join(provs), str(label)[:40])
                    continue
            seen.add(url)
            rows.append("- [%s](%s)" % (label, url))
    # ADR-0082：问题点名了省份，就按证据补最多 3 条本省官方页——不看正文引用、
    # 不看题面是模式还是赋分/志愿、也不写死省份。判定：标题/文号点名本省，
    # 或域名命中本省官方域；他省域、归不到本省的国家层面页一律不补
    # （补了又是家长眼里的「通用链接」）。本地证据同样参与（src_list 里的
    # 政策原文链接），但只认官方域（gov.cn/教育部/省域表），不认媒体/院校站。
    if explicit_provs:
        prov_set = set(explicit_provs)
        table = websearch.province_official_map()
        other_provs = [p for p in table if p not in prov_set]
        extra = 0
        for e in evidence or []:
            if extra >= 3:
                break
            # 联网条目：非官方一律不补；本地证据没有 tier，靠下面的官方域闸门。
            if e.get("web") and str(e.get("tier") or "") != "official":
                continue
            for link in (e.get("links") or []):
                url = str(link.get("url") or "")
                if not url.startswith("http") or url in seen or url in body:
                    continue
                host = _link_host(url)
                if websearch.domain_in_province(host, other_provs):
                    continue
                label = link.get("no") or link.get("title") or e.get("org") or "官方原文"
                if _mode_mismatch(label, url):
                    continue
                named = set(child_explicit_province("%s %s" % (label, e.get("title") or "")))
                if named and not (named & prov_set):
                    continue
                if not (websearch.is_national_domain(host)
                        or host == "gov.cn" or host.endswith(".gov.cn")
                        or websearch.domain_in_province(host, explicit_provs)):
                    continue
                if not ((named & prov_set) or websearch.domain_in_province(host, explicit_provs)):
                    continue
                seen.add(url)
                rows.append("- [%s](%s)" % (label, url))
                extra += 1
                LOG.info("[L-03] 政策原文补链 | %s | %s", "、".join(explicit_provs), str(label)[:40])
    if not rows:
        return ""
    return "\n\n---\n\n**政策原文（可点开核对）**\n" + "\n".join(rows) + "\n"


def bridge_status(cfg):
    """探一下 RAG 桥接是否在线，只用于启动提示。"""
    rag = cfg.get("rag", {})
    if not rag.get("enabled") or not rag.get("url"):
        return None
    try:
        from urllib.parse import urlparse

        u = urlparse(rag["url"])
        health = "%s://%s/health" % (u.scheme or "http", u.netloc)
        with open_bridge(health, timeout=2) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        if data.get("ok"):
            # vector_ok 是桥接启动 canary 的结果：False = 向量支路空手，
            # 检索只剩字面匹配，问答会拿不到真资料。None = text 模式未测。
            if data.get("vector_ok") is False:
                return "就绪（%d 个文件），但向量检索异常——检索将只剩字面匹配，请重建索引" % (data.get("docs") or 0)
            return "就绪（%d 个文件）" % (data.get("docs") or 0)
        return "加载中（稍等 20—80 秒）"
    except Exception:
        return "未启动"


def kb_files_status(cfg):
    """文件清单表一致性（spec D12/D13）：表行数 vs 桥接索引文件数。

    表悄悄过期时第一段筛选会按旧账挑文件（项目踩过库与盘漂移的坑），这里
    在健康面报警：不一致打 WARNING + consistent=false；桥接未起/清单缺失时
    返回 null 不误报。
    """
    try:
        from layers.file_catalog import load_catalog
        rows = len(load_catalog())
    except Exception as exc:
        return {"rows": None, "bridge_docs": None, "consistent": None,
                "error": str(exc)[:120]}
    docs = None
    rag = cfg.get("rag") or {}
    if rag.get("enabled") and rag.get("url"):
        try:
            from urllib.parse import urlparse

            u = urlparse(rag["url"])
            with open_bridge("%s://%s/health" % (u.scheme or "http", u.netloc),
                             timeout=2) as r:
                docs = (json.loads(r.read().decode("utf-8", "ignore")) or {}).get("docs")
        except Exception:
            docs = None
    consistent = None if (not rows or docs is None) else (rows == docs)
    if consistent is False:
        LOG.warning("[health] kb_files 一致性报警：清单 %d 行 vs 桥接索引 %d 份——"
                    "语料入库后需重跑 tools/build_kb_files.py 再同步桥接", rows, docs)
    return {"rows": rows, "bridge_docs": docs, "consistent": consistent}


# 实体缺口检测（2026-11-25）：问题点名「某校/某专业」，本次证据里又没出现该名称
# ——机器可判的缺口，触发定向联网（官方域优先），而不是让家长自己去查。
# 2026-12-09 审查收窄（ADR-0076）：原来的正则把「考分数高就能报考目标专业」
# 「不确定未来专业」当成实体，垃圾实体一路触发联网，还污染 _policy_need。
# 判据改成「先剥噪声、剥完必须像专有名词」：宁可少搜一次，也不拿垃圾实体去搜
# （定律四 安全侧）。院校必须带后缀、剥后 ≥2 字；专业名剥后 2—8 字、不含泛义词、
# 不以动词/否定词开头。
_ENTITY_SCHOOL = re.compile(r"([\u4e00-\u9fa5A-Za-z]{2,12})(大学|学院|中学|附中|学校)")
_ENTITY_MAJOR = re.compile(r"([\u4e00-\u9fa5]{2,6})专业")
# 只剥「明确的前置语」，不剥单字动词做命名（「考古学」会被剥成「古学」）——
# 剥不动的单字动词/否定词交给 _ENTITY_BAD_HEAD 直接拒。
_SCHOOL_PREAMBLE = ("孩子", "我家", "他家", "小孩", "目标是", "想报", "报考",
                    "考上", "考进", "想", "要", "报", "考")
_SCHOOL_BAD_HEAD = ("在", "到", "去", "读", "进", "上", "是", "的")
_MAJOR_PREAMBLE = ("孩子", "我家", "他家", "小孩", "目标是", "想报", "报考",
                   "考上", "考进", "不确定", "某个", "这个", "那个",
                   "想", "读", "要")
# 剥完仍含这些词 = 泛义短语，不是专有名词（「高就能报考目标」里藏着「报考/目标」）
_ENTITY_GENERIC = ("目标", "未来", "将来", "不确定", "热门", "冷门", "其他", "其它",
                   "相关", "所有", "任何", "任意", "报考", "想报", "考上", "考进",
                   "哪所", "一所", "这所", "那所", "某所", "什么", "哪个", "哪家",
                   # 2026-12-11 语料 2.7 实测：「满足选科要求就一定能学好专业」被专业
                   # 正则抓成实体「就一定能学好专业」——「就/一定」是程度/能愿副词，
                   # 剥不动也不该联网。坏头表按单字判定漏了「就」，这里按词补。
                   # 注意：泛词是子串匹配，「能」会误杀「人工智能」，不能收。
                   "就", "一定", "好学", "学会", "学好")
# 开头是动词/否定/指代的一律不当专业名（宁可少搜，不拿垃圾实体联网）
_ENTITY_BAD_HEAD = ("考", "报", "想", "读", "选", "填", "挑", "看", "找", "要",
                    "不", "无", "未", "该", "这", "那", "本", "个", "类",
                    "在", "到", "去", "上", "进")
# ADR-0099：_ENTITY_MAJOR 的前置捕获会把「体检结果对专业」这类短语当专业名
# （「三体检结果对专业」→ 去检索「选考科目要求」，跑偏）。只在专业名位置，
# 拒掉以连词/助词收尾、或含谓词/疑问/体检泛词的候选。
_ENTITY_MAJOR_REJECT = ("结果", "影响", "选择", "关于", "是否", "怎么", "如何",
                         "哪些", "哪个", "什么", "体检")


def _strip_entity_prefix(name, words):
    """从实体名头部循环剥前置语，剥不动就停。"""
    n = name
    changed = True
    while changed and n:
        changed = False
        for w in words:
            if w and n.startswith(w):
                n = n[len(w):]
                changed = True
                break
    return n


def _entity_gap(question, evidence, majors=True):
    """返回问题点名、但本次证据里没有出现的院校/专业名（可能为空）。

    majors=False 只认院校全名——_policy_need 用这个口径，避免专业泛词
    （「报考目标专业」）把「这题需要官方知识」的闸门打开。
    """
    q = str(question or "")
    ents = set()
    for m in _ENTITY_SCHOOL.finditer(q):
        cap = _strip_entity_prefix(m.group(1), _SCHOOL_PREAMBLE)
        if len(cap) < 2 or cap.startswith(_SCHOOL_BAD_HEAD):
            continue
        if any(w in cap for w in _ENTITY_GENERIC):
            continue
        ents.add(cap + m.group(2))
    if majors:
        for m in _ENTITY_MAJOR.finditer(q):
            cap = _strip_entity_prefix(m.group(1), _MAJOR_PREAMBLE)
            # 「学临床医学」剥成「临床医学」；但「学前教育」不能剥（剥完只剩
            # 「前教育」）——只有剩 ≥4 字才按动词剥「学」。
            if cap.startswith("学") and len(cap) - 1 >= 4:
                cap = cap[1:]
            if not (2 <= len(cap) <= 8):
                continue
            # ADR-0099：拒「体检结果对专业」这类谓词短语——以 对/的/和/与/及 收尾，
            # 或整段是「结果/影响/选择/…」的泛词描述。专有名词（临床医学、人工智能、
            # 对外汉语）不受影响。
            if cap.endswith(("对", "的", "和", "与", "及")):
                continue
            if any(w in cap for w in _ENTITY_MAJOR_REJECT):
                continue
            if cap.startswith(_ENTITY_BAD_HEAD) or any(w in cap for w in _ENTITY_GENERIC):
                continue
            ents.add(cap + "专业")
    hay = "\n".join((e.get("file_name") or "") + "\n" + (e.get("content") or "")
                    for e in evidence or [])
    return sorted(x for x in ents if x not in hay)


def entity_gap_query(search_query, miss):
    """实体缺口的联网查询词（ADR-0076）。

    省名只取**问题点名**的省，绝不硬编码：问题没点名省时不拼省名——官方域
    由 websearch.search 的 provinces 参数按档案省限定（ADR-0075）；查询词里
    再拼一次会让 search 把代码拼的省当成「问题点名」（日志与域限定双错）。
    """
    ents = " ".join(miss[:2])
    try:
        named = websearch._provinces_in(search_query)
    except Exception:
        named = []
    if named:
        return "%s %s 选考科目要求" % ("、".join(named), ents)
    return "%s 选考科目要求" % ents


def _policy_need(question, evidence, cfg=None):
    """本题是不是「需要官方知识/政策」的题（2026-12-09 用户口径）。

    教养/习惯类问题（自制力差、叛逆、要不要报班）在官方域里根本没有答案，
    联网只会搜回「少年班神童」这类泛新闻；用户口径是这类交模型通识回答，
    只有需要官方知识/政策时才联网。判据三个锚点，任一命中即算：
      ①政策主题词，分两档（2026-12-10 收口，定律二）：
        强词（赋分/录取/志愿… → websearch._POLICY_TOPIC_STRONG）单命中即算；
        话题词（选科/高考/报考 → _POLICY_TOPIC_SOFT）需与政策对象词
        （政策/规定/要求/时间/能报… → _POLICY_OBJECT_WORDS）共现才算——
        「选科时特别纠结怎么办」「选科优先看成绩还是兴趣」问的是方法/心理，
        不因带「选科」二字就被当政策题。回退开关 web_search.policy_topic_gate
        （缺省 true；false = 恢复 ADR-0073 旧口径：全词单命中）。
      ②点名院校且证据里没有（_entity_gap 只看院校：专业名判据会被「报考目标专业」
        这类泛词污染，2026-12-09 ADR-0076）
      ③点名省份（websearch._provinces_in）
    只看问题本身，不看任何后拼的背景词——背景是自己塞的，不能自己给自己放行。
    """
    q = str(question or "")
    gate = bool((((cfg or {}).get("web_search") or {}).get("policy_topic_gate", True)))
    if gate:
        if any(t in q for t in getattr(websearch, "_POLICY_TOPIC_STRONG", ())):
            return True
        if (any(t in q for t in getattr(websearch, "_POLICY_TOPIC_SOFT", ()))
                and any(o in q for o in getattr(websearch, "_POLICY_OBJECT_WORDS", ()))):
            return True
    elif any(t in q for t in getattr(websearch, "_POLICY_TOPICS", ())):
        return True
    # ④ 幼小初升学（2026-12-18 升学政策入口）：强词单命中即算；软词（入学/报名/
    #    材料/审核）需与政策对象词共现——「孩子刚入学不适应」是习惯题，不联网。
    if any(t in q for t in getattr(websearch, "_POLICY_STRONG_XUESHENG", ())):
        return True
    if (any(t in q for t in getattr(websearch, "_POLICY_SOFT_XUESHENG", ()))
            and any(o in q for o in getattr(websearch, "_POLICY_OBJECT_WORDS", ()))):
        return True
    if _entity_gap(q, evidence, majors=False):
        return True
    try:
        return bool(websearch._provinces_in(q))
    except Exception:
        return False


# W-14 官方硬事实缺口（ADR-0098，2026-12-22）：挑证判 partial 且缺项是官方硬事实
# （时间节点/规定/报名/补报/截止/锁科）时也补一轮定向官方域联网。只认缺项文本，
# 不叠 _policy_need：那套词表对「什么时候定选科」「中途还能调整选科吗」恒 False
# （2026-12-22 评审实测），会把本分支要救的题挡在门外；策略类 partial 的缺项
# （中等生选科策略/组合推荐/冲稳保梯度）不含这些强标记，不会误触发。
# 不用裸「时间」「调整」——「缺时间安排建议」「缺调整心态方法」会误伤。
_PARTIAL_OFFICIAL_WORDS = ("官方", "规定", "报名", "补报", "截止", "时间节点", "锁科",
                          "专业受限", "体检结论", "体检受限", "退档")
_HIGH_RISK_Q_WORDS = ("色弱", "色盲", "体检", "退档", "专业受限", "不能录取", "不宜就读")
_HIGH_RISK_MISS_WORDS = ("规则", "规定", "要求", "受限", "退档", "体检", "条件", "限制", "政策", "细则")
_OFFICIAL_GAP_MAP = {
    "time": "时间节点", "official": "官方政策", "official_policy": "官方政策",
    "medical": "体检受限", "body": "体检受限", "selection": "选科要求",
    "major": "专业受限", "admission": "录取规则",
}


def _partial_official_gap(pk, question=""):
    """挑证 partial 且缺项是官方硬事实 → 返回缺项文本，否则空串（W-14 判据）。

    ADR-0100：优先认 E-08 的结构化 official_gap；模型漏字段时退回关键词，
    并对高风险政策意图（色弱/体检/退档/专业受限）+ 政策类缺项做确定性兜底。
    """
    pk = pk or {}
    if pk.get("mode") != "model":
        return ""
    if str(pk.get("answerable") or "") != "partial":
        return ""
    miss = str(pk.get("ans_missing") or "")
    og = pk.get("official_gap") or pk.get("official_gaps") or pk.get("gap_kind") or ""
    if isinstance(og, (list, tuple)):
        og = "、".join(str(x) for x in og if x)
    og = _OFFICIAL_GAP_MAP.get(str(og).strip().lower(), str(og).strip())
    if og.lower() not in ("", "none", "no", "null", "无", "没有", "不涉及", "无缺口"):
        return qclog.brief((og + " " + miss).strip(), 80)
    for w in _PARTIAL_OFFICIAL_WORDS:
        if w and w in miss:
            return miss
    q = str(question or "")
    if any(w in q for w in _HIGH_RISK_Q_WORDS) and any(w in miss for w in _HIGH_RISK_MISS_WORDS):
        return miss
    return ""


# ── ADR-0099 阶段三：W-14 联网是否真的补上了官方缺口（W-15 三态）──────
# 只给「有把握没补上」的题记 W-15 并追加软口径；不确定一律 None，宁漏勿误。
_WEB_GAP_TIME_NEED = ("时间节点", "报名", "补报", "截止", "日期", "时间表", "时间安排")
_WEB_GAP_TIME_ANCHORS = ("报名", "补报", "截止", "时间节点", "时间表", "时间安排", "日程",
                         "什么时候", "何时", "几月")
_WEB_GAP_ADJUST = ("调整", "改选", "改科", "换科", "变更", "锁科")
_WEB_GAP_ADJUST_ACTS = ("调整", "改选", "改科", "换科", "变更", "退选", "重选", "锁科")
_WEB_GAP_SUBJECT = ("选科", "选考")
_WEB_GAP_BODY_TOPIC = ("体检", "色弱", "色盲", "视力", "身体条件", "指导意见",
                       "不宜就读", "不予录取")
_WEB_GAP_LIMIT = ("受限", "专业受限", "不能录取", "不予录取", "不得录取", "不宜就读", "退档", "限制")
_WEB_GAP_STOP = ("本省官方", "官方原文", "官方文件", "官方", "本省", "文件", "规定", "通知",
                 "细则", "政策", "要求", "规则", "相关", "具体", "对应", "内容", "说明",
                 "材料", "信息", "条款", "原文", "最新", "相应", "部分", "方面", "以及",
                 "与", "和", "及", "或", "的", "等")


def _web_gap_filled(ans_missing, web_items):
    """W-14 官方层校验：True 覆盖 / False 未覆盖（必记 W-15）/ None 非官方缺口。

    ADR-0100：缺口要求官方时，只看 tier=official 的条目；official 层为 0、
    或官方条目未同时覆盖主题与条件/时间，一律 False，不再退回 True/None。
    """
    miss = str(ans_missing or "")
    if not miss:
        return None
    official = [it for it in (web_items or [])
                if (it or {}).get("tier") == "official" or (it or {}).get("official") is True]
    texts = ["%s\n%s" % ((it or {}).get("title") or "", (it or {}).get("content") or "")
             for it in official]

    def _has(words, text):
        return any(w in text for w in words)

    def _both(a_words, b_words):
        return any(_has(a_words, t) and _has(b_words, t) for t in texts)

    category = None
    if any(w in miss for w in _WEB_GAP_SUBJECT):
        if any(w in miss for w in _WEB_GAP_TIME_NEED):
            category = (_WEB_GAP_SUBJECT, _WEB_GAP_TIME_ANCHORS)
        elif any(w in miss for w in _WEB_GAP_ADJUST):
            category = (_WEB_GAP_SUBJECT, _WEB_GAP_ADJUST_ACTS)
        elif any(w in miss for w in ("规定", "政策", "办法", "通知", "意见", "方案")):
            category = (_WEB_GAP_SUBJECT, ("规定", "政策", "办法", "通知", "意见", "方案"))
    if category is None and any(w in miss for w in (
            _WEB_GAP_BODY_TOPIC + ("受限", "退档", "专业受限"))):
        category = (_WEB_GAP_BODY_TOPIC, _WEB_GAP_LIMIT)
    if not texts:
        return False
    if category is not None:
        return bool(_both(category[0], category[1]))
    # ADR-0100：未知类别（如「广东本省官方文件与赋分细则」）不再返回 None；
    # 从缺项抽省份 + 主题词，官方文本必须逐项覆盖，覆盖不足一律 False → W-15。
    # 只认官方层：未标注/非官方结果即使讲了同一主题也不算补上。
    tokens = []
    rem = str(ans_missing or "")
    try:
        for p in websearch._provinces_in(miss):
            if p and p not in tokens:
                tokens.append(str(p))
            rem = rem.replace(str(p), " ")
    except Exception:
        pass
    for w in sorted(_WEB_GAP_STOP, key=len, reverse=True):
        rem = rem.replace(w, " ")
    rem = re.sub(r"[\s，,。；;、：:（）()【】\[\]“”\"'《》?？!！]+", " ", rem)
    for x in rem.split():
        if len(x) >= 2 and x not in tokens:
            tokens.append(x)
    if not tokens:
        return False
    blob = "\n".join(texts).lower()
    return all(tok.lower() in blob for tok in tokens)


# ── ADR-0099 阶段二：届别护栏 G-19 ─────────────────────────────────
# 问的是 2028 届高二/2029 届高一，资料最新只到 2027 届 → 必须把「往届参考」的
# 口径钉进 answer_note，防止模型把上届日期说成「现在正是窗口期」。
_COHORT_TIME_WORDS = ("调整", "改选", "改科", "换科", "变更", "什么时候", "何时",
                      "报名", "补报", "截止", "时间节点", "锁科")
_COHORT_GAP_TIME_WORDS = ("时间节点", "报名", "补报", "截止", "日期")
_COHORT_ADJUST_WORDS = ("调整", "改选", "改科", "换科", "变更")
_COHORT_PREV_DATE = re.compile(r"(20\d{2})\s*届|(20\d{2})\s*年\s*\d{1,2}\s*月\s*\d{1,2}")
# 条件③的日期/届别必须带「时间事件」语境才算上届流程；只在政策背景里写
# 「北京 2027 届口径…」且题目不问时间的不算（2026-12-22 真实验收 Q1 误触发）。
_COHORT_DATE_CONTEXT = _COHORT_TIME_WORDS + ("时间", "日期", "日程", "窗口", "时间表", "时间安排", "安排")


def _grade_base(grade):
    """剥掉槽位后缀括号（（家长本次说明）/（本会话已知）…）并归一。"""
    g = re.sub(r"（[^）]*）", "", str(grade or ""))
    g = re.sub(r"\([^)]*\)", "", g).strip()
    return norm_grade(g) or g


def _evidence_years(evidence, web_items=None):
    """同 validity_gate 口径取证据年份（e.year 优先，否则正文首个 20xx 年）。"""
    years = []
    for e in list(evidence or []) + list(web_items or []):
        e = e or {}
        y = e.get("year") or ""
        y = re.sub(r"\D", "", str(y))[:4]
        if not y:
            text = "%s\n%s" % (e.get("title") or "", e.get("content") or "")
            mm = re.search(r"(20\d{2})\s*年", text)
            y = mm.group(1) if mm else ""
        if y:
            try:
                years.append(int(y))
            except Exception:
                pass
    return years


def _cohort_guard(grade, year, question, evidence, web_items=None, ans_missing="",
                  search_query=None):
    """届别护栏（ADR-0099）：有效年级的毕业届晚于资料最新年份且题碰时间 → 硬约束。"""
    base = _grade_base(grade)
    idx = grade_idx({"grade": base})
    if idx is None or idx < 9 or idx > 11:
        return None
    try:
        guard_year = int(year) + 12 - idx
    except Exception:
        return None
    years = _evidence_years(evidence, web_items)
    if not years or guard_year <= max(years):
        return None
    q = "%s %s" % (question or "", search_query or "")
    reasons = []
    if any(w in q for w in _COHORT_TIME_WORDS):
        reasons.append("时间敏感")
    if ans_missing and any(w in str(ans_missing) for w in _COHORT_GAP_TIME_WORDS):
        reasons.append("官方缺项=时间")
    prev_date = False
    for e in list(evidence or []) + list(web_items or []):
        e = e or {}
        text = "%s\n%s" % (e.get("title") or "", e.get("content") or "")
        if not any(w in text for w in _COHORT_DATE_CONTEXT):
            continue
        for mm in _COHORT_PREV_DATE.finditer(text):
            yy = int(mm.group(1) or mm.group(2))
            if yy < guard_year:
                prev_date = True
                break
        if prev_date:
            break
    if prev_date:
        reasons.append("含往届日期/届别")
    if not reasons:
        return None
    note = ("本轮按 %d 届%s作答（家长本次说明优先于档案）。证据里的上一届报名/补报日期"
            "只能作为上届流程参考。不得说「现在正是窗口期」「今年 3 月」；每条具体日期"
            "必须标明所属届别；%d 届安排如未公布，只写「参考上届流程，具体以当年官方通知"
            "为准。」" % (guard_year, base, guard_year))
    if idx in (9, 10) and any(w in q for w in _COHORT_ADJUST_WORDS):
        note += ("还要分清两条路径：①校内走班调整——按学校教务安排，没有统一官方窗口；"
                 "②高考报名时选报等级考科目/变更——按当届官方通知。不要用「北京允许在"
                 "高考报名时改」统摄全题。")
    return {"grade": base, "year": guard_year, "reasons": reasons, "note": note}


def _intent_guard(question, cfg, child=None, agent=None):
    """判题型，异常不外抛（ADR-0067 意图前置用）。

    与 prepare 里原来的 `_detect` 闭包同口径：判定失败不能让整次 prepare 500，
    退化成「未启用」，调用方按空类型继续走。
    """
    try:
        return detect_intent(question, cfg, child, agent, want_ask=False)
    except Exception as exc:
        LOG.warning("T-00 类型前置判定异常：%s", exc)
        return None, "判定异常（%s）" % type(exc).__name__


def _display_name(agent):
    """对外展示名：manifest display_name 优先，缺省回内名（ADR-0085）。"""
    a = agent or {}
    return str(a.get("display_name") or a.get("name") or a.get("id") or "")


def _career_chain_cfg(cfg):
    c = ((cfg or {}).get("intent") or {}).get("career_chain") or {}
    return c if isinstance(c, dict) else {}


def _career_chain_note(question, cfg, answer="", agent_id=""):
    """对话结尾固定提醒（ADR-0086）：命中触发词时追加 config 的 dialog_text。

    只对涉及选科/专业/职业/就业/升学等问题追加；答案里已含该句不重复。
    固定句不含数字与 [n]，不影响 G-12/G-13/G-14 校验。

    升学政策入口一律不追加（2026-12-18 P4）：提醒线是「高中选科→专业→就业」，
    幼小初政策题无关；「在京务工**就业**材料」命中触发词「就业」会在政策回答
    末尾冒出选科提醒（2026-12-18 实测）。
    """
    if agent_id == "policy":
        return ""
    c = _career_chain_cfg(cfg)
    if not c.get("enabled", True):
        return ""
    text = str(c.get("dialog_text") or "").strip()
    if not text:
        return ""
    words = c.get("trigger_words") or []
    if not isinstance(words, list):
        words = []
    q = str(question or "")
    if not any(str(w).strip() and str(w) in q for w in words):
        return ""
    if text in str(answer or ""):
        return ""
    head = str(c.get("dialog_head") or "重要提醒").strip()
    return "\n\n**%s**\n\n%s" % (head, text)


def _public_agent(agent):
    """返回给前端的专家对象：name 用对外展示名，内部提示词仍用 manifest.name。"""
    return {"id": (agent or {}).get("id"), "name": _display_name(agent),
            "persona": (agent or {}).get("persona", "")}


def _health_entries(cfg):
    """前端入口列表（ADR-0085）：app.entries 的顺序与文案 + manifest display_name。"""
    raw = (cfg.get("app") or {}).get("entries") or {}
    if not isinstance(raw, dict):
        return []
    try:
        exps = {a["id"]: a for a in load_experts(cfg=cfg)}
    except Exception:
        exps = {}
    out = []
    for eid, item in raw.items():
        exp = exps.get(eid)
        if not exp or not isinstance(item, dict):
            continue
        out.append({
            "id": eid,
            "name": _display_name(exp),
            "desc": str(item.get("desc") or ""),
            "opening": str(item.get("opening") or ""),
            "examples": [str(x) for x in (item.get("examples") or []) if str(x).strip()],
            # 入口扩展（ADR-0085 增节）：首页只展示 featured 卡片（最多 4 张），
            # 其余/全部走底部弹层，按 group 分组 —— 专家多了也不挤占首屏。
            "group": str(item.get("group") or "其他"),
            "featured": bool(item.get("featured", True)),
            # 报告入口（2026-12-18 升学政策入口）：report=false 的入口不显示
            # 「生成规划报告」按钮（政策事实题对话闭环，不带九板块报告）。
            # 只是前端按钮门，/api/report 本身不按入口拦（与既有报告门在前端一致）。
            "report": bool(item.get("report", True)),
        })
    return out


def _prepare_split_response(cfg, rid, question, search_query, child, trace, subs,
                            session_district=""):
    """通用入口多维度的 prepare 响应（ADR-0085）。

    每路子问题各自 rag_search(kb_scope=子专家) + 省籍过滤；证据合并成全局统一编号
    （chunk_id 去重），每路保留自己的 evidence 子集（全局 id）。返回 split 供
    /api/chat/stream 生成子答案与汇总；任何一路检索异常返回 None 回退单链路。

    2026-12-18 评审修复（P0-2 拆分链路三断点之一）：新增 session_district，
    子路 E-15 区过滤不再传空串，会话区优先才生效。
    """
    rag_cfg = cfg.get("rag") or {}
    use_pool = bool(rag_cfg.get("rerank", True))
    per_doc_cap = max(1, int(rag_cfg.get("per_doc_cap") or 3))
    pool_top_k = int(rag_cfg.get("candidates") or 20) if use_pool else None
    exps = {a["id"]: a for a in load_experts(cfg=cfg)}
    ws_cfg = cfg.get("web_search") or {}
    pprov = _profile_province_list(child)
    lanes = []
    for it in subs:
        ag = exps.get(it.get("agent"))
        if not ag or not it.get("query"):
            continue
        try:
            ev, ev_src, cov, _pool = rag_search(
                it["query"], cfg, rid, top_k=pool_top_k, per_doc_cap=per_doc_cap,
                agent=ag["id"])
            ev, _dropped = _filter_evidence_by_province(ev, it["query"], rid)
            ev, _dist_dropped = _filter_evidence_by_district(
                ev, it["query"], session_district, child, ag["id"], rid)
        except Exception as exc:
            LOG.warning("[%s] D-02 子问题检索失败（%s），放弃拆分：%s",
                        rid, ag["id"], str(exc)[:120])
            return None
        ev = ev or []
        cov = cov or {}
        web_trace = []
        # ADR-0085 增节：省份缺口联网白名单——复合问法里某一路点名了省份、而该路
        # 本地 kb_scope 没有该省文件时，沿用 ADR-0061 同口径补该省官方源。否则
        # 「河北采用什么模式」换个复合问法就丢了省考试院链接（与单链路不一致）。
        if ws_cfg.get("on_province_gap") and websearch.enabled(cfg):
            # 拆分路 policy 省名兜底（2026-12-18 评审，Q35 一致性）：policy 路零点名
            # 省时按北京定向，与单链路 _pprov 同口径，避免拆分后挂不到北京官方域。
            _lane_prov = list(pprov or [])
            if ag["id"] == "policy" and not _lane_prov \
                    and not websearch._provinces_in(it["query"]):
                _lane_prov = ["北京"]
            pmiss = _province_gap(it["query"], ev)
            if pmiss:
                _pk = cov.get("pick") or {}
                if not province_gap_needs_web(_pk, cfg):
                    LOG.info("[%s] W-06 拆分路本地资料够用，不联网 | 路=%s | 省=%s | %s",
                             rid, ag["id"], "、".join(pmiss), _pk.get("province_note") or "-")
                    web_trace.append(("W-06", "拆分路 %s 本地资料可用，未联网（本地无%s官方文件）"
                                      % (_display_name(ag), "、".join(pmiss))))
                else:
                    _wcfg = dict(cfg)
                    _wcfg["web_search"] = dict(ws_cfg)
                    _wcfg["web_search"]["official_first"] = True
                    LOG.info("[%s] W-01 拆分路省份缺口联网 | 路=%s | 省=%s",
                             rid, ag["id"], "、".join(pmiss))
                    web_res = websearch.search(it["query"], _wcfg, rid, _lane_prov)
                    if web_res:
                        cred = {"official": "网络来源（官方）",
                                "unofficial": "网络来源（非官方平台）",
                                "unknown": "网络来源（公开资料）"}
                        base = len(ev)
                        for j, r in enumerate(web_res, 1):
                            tier = r.get("tier") or ("official" if r.get("official") else "unknown")
                            _ev = {
                                "id": base + j,
                                "title": r["title"],
                                "content": r["content"],
                                "source": "web:%s" % r["domain"],
                                "org": r["domain"],
                                "credibility": cred.get(tier, cred["unknown"]),
                                "tier": tier,
                                "year": "",
                                "score": None,
                                "web": True,
                            }
                            if tier == "official":
                                _ev["links"] = [{"url": r["url"], "title": r["title"]}]
                            ev.append(_ev)
                        cov = dict(cov)
                        cov["web"] = {
                            "trigger": "province-gap", "n": len(web_res),
                            "official": sum(1 for r in web_res if r.get("tier") == "official"),
                            "unofficial": sum(1 for r in web_res if r.get("tier") == "unofficial"),
                            "unknown": sum(1 for r in web_res if (r.get("tier") or "unknown") == "unknown"),
                        }
                        if cov.get("status") in ("none", "skipped"):
                            cov["status"] = "web"
                        web_trace.append(("W-01", "拆分路 %s 省份缺口联网补充 %d 条（官方 %d）"
                                          % (_display_name(ag), len(web_res), cov["web"]["official"])))
                    else:
                        LOG.warning("[%s] W-02 拆分路联网空手（路=%s | 省=%s）",
                                    rid, ag["id"], "、".join(pmiss))
                        web_trace.append(("W-02", "拆分路 %s 省份缺口联网空手，按原路径作答"
                                          % _display_name(ag)))
        lanes.append({"agent_obj": ag, "question": it["query"], "evidence": ev,
                      "coverage": cov, "rag_source": ev_src or "rag", "web_trace": web_trace})
    if len(lanes) < 2:
        return None
    merged, key2id, per_ids = [], {}, []
    for lane in lanes:
        ids = []
        for e in lane["evidence"]:
            key = str(e.get("chunk_id") or "") or (
                str(e.get("title") or "") + "|" + str(e.get("content") or "")[:80])
            gid = key2id.get(key)
            if gid is None:
                e2 = dict(e)
                gid = len(merged) + 1
                e2["id"] = gid
                key2id[key] = gid
                merged.append(e2)
            if gid not in ids:
                ids.append(gid)
        per_ids.append([merged[gid - 1] for gid in ids])
    out_subs, trace_tail = [], []
    for i, lane in enumerate(lanes):
        ag = lane["agent_obj"]
        ag_ev = per_ids[i]
        sub_gate = validity_gate(lane["question"], ag_ev)
        sub_kind = disclaimer_for(lane["question"], ag)
        sub_intent, _why = _intent_guard(lane["question"], cfg, child, ag)
        out_subs.append({
            "question": lane["question"],
            "agent": _public_agent(ag),
            "evidence": ag_ev,
            "coverage": lane["coverage"],
            "gate": sub_gate,
            "kind": sub_kind,
            "intent": {"id": sub_intent["id"], "name": sub_intent["name"]} if sub_intent else None,
        })
        trace_tail.append({"code": "D-02", "text": "子问题「%s」→ %s（%s 段）" % (
            lane["question"][:24], _display_name(ag), len(ag_ev))})
        for _wc, _wt in (lane.get("web_trace") or []):
            trace_tail.append({"code": _wc, "text": _wt})
    primary = lanes[0]["agent_obj"]
    primary_intent, _ = _intent_guard(question, cfg, child, primary)
    top_kind = disclaimer_for(question, primary)
    top_gate = validity_gate(question, merged)
    trace_out = list(trace) + [{"code": "D-01", "text": "通用入口多维拆分：%s" % " + ".join(
        "%s（%s）" % (_display_name(l["agent_obj"]), l["question"][:20]) for l in lanes)}] + trace_tail
    LOG.info("[%s] D-01 通用入口多维拆分 | %d 路 | 合并证据 %d 段", rid, len(lanes), len(merged))
    return {
        "agent": _public_agent(primary),
        "trace": trace_out,
        "slots": {},
        "missing": [],
        "form": None,
        "post_form": None,
        "answer_mode": "multi",
        "profile_mask": [],
        "answer_note": "",
        "grade_conflict_note": "",
        "flow": "direct",
        "flow_note": "",
        "evidence": merged,
        "coverage": lanes[0]["coverage"],
        "retrieval": (lanes[0]["coverage"] or {}).get("retrieval") or {},
        "evidence_pool": [],
        "gate": top_gate,
        "kind": top_kind,
        "child_brief": child_brief(child),
        "intent": {"id": primary_intent["id"], "name": primary_intent["name"]} if primary_intent else None,
        "session_context": {},
        "mode": "real",
        "rag_source": lanes[0].get("rag_source") or "rag",
        "suggestion": "",
        "deep_plan_offer": False,
        "deep_plan_text": "",
        "split": out_subs,
    }


def _filter_evidence_by_province(evidence, question, rid="-"):
    """问题点名省份时，丢掉**标题属于别的省**的本地证据（ADR-0068）。

    2026-12-08 实测：问「河北采用什么模式」，本地 12 段证据里仍混着
    「1.1 北京的制度定性」（04-029）——这次模型恰好没引用它，但只要引用了，
    河北的答案里就会冒出北京的规则。挂链层（ADR-0061）已经挡了「他省链接」，
    但证据层一直没挡「他省资料」，模型手里有就可能用。

    判定口径：只按**标题**判归属，不看正文——「与3+1+2省份的硬对比」这类
    全国对比资料标题不带省名，必须保留（它对广东/河北都是有用的）。
    问多个省（双省对比）时取并集，各省的都留。
    """
    provs = set(websearch._provinces_in(question))
    if not provs or not evidence:
        return evidence or [], 0
    kept, dropped = [], []
    for e in evidence or []:
        title = str(e.get("title") or "")
        file_name = str(e.get("file_name") or "")
        own = set(websearch._provinces_in(title + " " + file_name))
        if own and not (own & provs):
            dropped.append(title[:30] or file_name[:30])
            continue
        kept.append(e)
    if dropped:
        LOG.info("[%s] E-14 他省资料已剔除 %d 段（问 %s）| %s",
                 rid, len(dropped), "、".join(sorted(provs)), "；".join(dropped[:3]))
    return kept, len(dropped)


def _province_gap(question, evidence):
    """返回问题点名、但证据里没有本地政策文件的省份（ADR-0061，可能为空）。

    「证据里没有」按证据标题/文件名判定：库里语料以北京为主，问河北时命中的
    12 段证据全是全国对比或北京文件，标题里一个「河北」都没有——这正是要
    联网补的缺口。正文里出现过省名不算覆盖（对比表、五批名单里都列了河北，
    但名单提及不等于有河北省的政策文件），只认标题归属。
    """
    provs = child_explicit_province(question)
    if not provs:
        return []
    hay = "\n".join("%s\n%s" % (e.get("title") or "", e.get("file_name") or "")
                   for e in evidence or [])
    return [p for p in provs if p not in hay]


# 北京区级行政区名（升学政策语料按区建目录：01-东城区 … 17-燕山、18-经开区）。
# 简称用于问题文本与证据标题匹配；正式名只用于人读，不参与比较。
_DISTRICT_ALIASES = (
    ("东城", "东城区"), ("西城", "西城区"), ("朝阳", "朝阳区"), ("丰台", "丰台区"),
    ("石景山", "石景山区"), ("海淀", "海淀区"), ("门头沟", "门头沟区"), ("房山", "房山区"),
    ("通州", "通州区"), ("顺义", "顺义区"), ("昌平", "昌平区"), ("大兴", "大兴区"),
    ("怀柔", "怀柔区"), ("平谷", "平谷区"), ("密云", "密云区"), ("延庆", "延庆区"),
    ("燕山", "燕山地区"), ("经开", "经开区"),
)
_DISTRICT_DIR_RE = re.compile(r"^升学政策/北京/\d{2}-([^/]+)/")


def _districts_in(text):
    """文本里点名的区（返回简称集合）。「全市」不在此列（=不过滤哨兵）。"""
    s = str(text or "")
    return {short for short, _full in _DISTRICT_ALIASES if short in s}


def _is_district_all(text):
    """「全市」哨兵：文本里写了「全市」就表示不做区级过滤（不拼接档案区）。

    2026-12-18 评审修复（缺口 A）：此前只在 docstring 里写「全市不过滤」，代码
    实际未实现——问句/会话「全市」会穿透到档案区，把档案区以外的区级证据全部
    剔掉。此函数作为统一哨兵供 P1 拼查询与 E-15 区过滤共用。
    """
    return "全市" in str(text or "")


def _district_full(text):
    """文本里点名的第一个区（正式名，如「海淀区」）；没点名返回空串。

    用于把会话/档案区拼进检索查询（P1），取正式名便于检索与提示词对齐。
    """
    s = str(text or "")
    for short, full in _DISTRICT_ALIASES:
        if short in s:
            return full
    return ""


def _district_of_evidence(e):
    """证据归属的区（简称集合）：先看标题/文件名，抽不到查目录表 rel 的目录段。

    实测（2026-12-18）：桥接证据的 source 只带文件名、不带路径，区级文件里
    「05-延迟入学（2026）.md」「01-2025年小学招生计划及结果（48校）.md」这类
    标题不带区名——必须靠 kb_files.jsonl 的 rel（升学政策/北京/01-东城区/…）
    兜底判归属。市级/国家文件、《16区幼升小横向对照》两处都抽不到 → 空集（保留）。
    """
    ds = _districts_in("%s %s" % (e.get("title") or "", e.get("file_name") or ""))
    if ds:
        return ds
    try:
        from layers.file_catalog import rel_of
        rel = rel_of(e.get("file_name") or "")
    except Exception:      # 目录表缺失不能拖垮检索
        rel = ""
    m = _DISTRICT_DIR_RE.match(rel or "")
    return _districts_in(m.group(1)) if m else set()


def _filter_evidence_by_district(evidence, question, session_district, child, agent_id, rid="-"):
    """升学政策入口：问题点名某区时，丢掉**标题/目录属于别的区**的本地证据（E-15）。

    口径与 ADR-0068 省份过滤同构：只按证据标题 + 文件名 + 目录表 rel 判归属，
    不看正文——标题和目录都抽不到区名的（市级/国家文件、《16区幼升小横向对照》）
    必须保留，它对每个区都有用。

    触发来源优先级：本轮问题文本 > session_slots 回传 > 档案 district
    （追问换区「那西城呢」时新区必须盖过旧区）。「全市」或三处都抽不到区 → 不过滤。
    只对 policy 生效（安全侧：其他入口既有行为不变）。
    """
    if agent_id != "policy" or not evidence:
        return evidence or [], 0
    # 「全市」哨兵（2026-12-18 评审修复，缺口 A）：问句或会话区点名「全市」
    # 即不过滤——否则档案区（如海淀区）会被当成目标区，把他区证据全剔。
    if _is_district_all(question) or _is_district_all(session_district):
        return evidence or [], 0
    provs = set(_districts_in(question))
    if not provs:
        provs = set(_districts_in(session_district))
    if not provs:
        provs = set(_districts_in((child or {}).get("district") or ""))
    if not provs:
        return evidence, 0
    kept, dropped = [], []
    for e in evidence or []:
        own = _district_of_evidence(e)
        if own and not (own & provs):
            dropped.append(str(e.get("title") or e.get("file_name") or "")[:30])
            continue
        kept.append(e)
    if dropped:
        LOG.info("[%s] E-15 他区资料已剔除 %d 段（问 %s）| %s",
                 rid, len(dropped), "、".join(sorted(provs)), "；".join(dropped[:3]))
    return kept, len(dropped)


def province_gap_needs_web(pick, cfg=None):
    """省份缺口是否该联网补官方源（ADR-0071）。

    ADR-0069 让挑证模型判 province_ok，但它的定义是「全国通用规则也算 true」——
    问广东、候选全是全国模式总览时它判 true，于是「本地无广东文件」反而被
    判成「本地够用」，不联网、零官方链接（2026-12-08 实测两轮同题一次联网
    一次不联网）。这里改看同一次挑证的 answerable：只有「省籍匹配且能直接
    答完整」才不联网，partial/no 一律补本省官方源。

    web_search.province_gap_full_only=false 回到只看 province_ok 的旧口径。
    """
    if not bool(((cfg or {}).get("web_search") or {}).get("province_gap_full_only", True)):
        return (pick or {}).get("province_ok") is not True
    p = pick or {}
    if p.get("province_ok") is not True:
        return True
    return str(p.get("answerable") or "") != "full"


class ConsultFallback(Exception):
    """问诊生成在开口前失败（F-02）：交给标准流重答，不向家长报错。

    只在 SSE 未开始时抛出——已经吐字的中途失败仍按 G-09 在原链路内报错。
    """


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

    def _csv(self, text, filename):
        """导出 CSV（管理台 A 块）：UTF-8-SIG 让 Excel 直接认出中文，不用另存。"""
        data = b"\xef\xbb\xbf" + str(text or "").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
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

    def _chat_split(self, cfg, rid, qid, question, child_for_prompt, split_in,
                    evidence, t_gen, coverage=None):
        """通用入口多维度拆分生成（ADR-0085）：每路子答案独立生成 → 汇总组装
        → 保真校验（缺 → 重试一次 → 仍缺原样拼接）→ 12 字/帧伪流式推送。

        返回 True 表示已完整处理（含 done 帧）；False 表示子答案生成失败，
        调用方回落现有标准单链路（同一请求里主问题/主专家/合并证据都已就绪）。
        """
        sp_cfg = (cfg.get("intent") or {}).get("split") or {}
        if not isinstance(sp_cfg, dict):
            sp_cfg = {}
        exps = {a["id"]: a for a in load_experts(cfg=cfg)}
        lanes = []
        for it in split_in or []:
            if not isinstance(it, dict):
                continue
            sub_q = str(it.get("question") or "").strip()
            ag = it.get("agent") if isinstance(it.get("agent"), dict) else {}
            exp = exps.get(str(ag.get("id") or "").strip())
            if not sub_q or not exp:
                continue
            lanes.append({
                "question": sub_q, "expert": exp,
                "evidence": it.get("evidence") or [],
                "coverage": it.get("coverage") or {},
                "gate": it.get("gate") or {},
                "kind": it.get("kind") or "GENERAL",
            })
        if len(lanes) < 2:
            return False
        sub_max = max(400, int(sp_cfg.get("sub_max_tokens") or 1600))
        # 汇总要放下两路子答案且提示词要求不删减：上限至少 2×子答案上限 + 800 余量
        # （ADR-0085 ②：2026-12-15 复核发现 1800×2 > 2400 会把汇总逼成删减/截断）
        asm_max = max(600, int(sp_cfg.get("assembly_max_tokens") or 4000))
        asm_max = max(asm_max, 2 * sub_max + 800)

        def _gen(ln):
            # 线程换了：重新绑 rid，日志才落到同一问文件
            qclog.bind(qid, question)
            try:
                msgs = build_messages(ln["question"], ln["expert"], child_for_prompt, {},
                                      ln["evidence"], ln["gate"], ln["kind"], intent=None,
                                      coverage=ln["coverage"], mode="split_sub")
            except Exception as exc:
                return "", "prompt: %s" % exc
            err = ""
            for att in (1, 2):
                try:
                    out = (llm_complete(cfg, msgs, max_tokens=sub_max,
                                        temperature=0.3) or "").strip()
                    if out:
                        LOG.info("[%s] D-02 子答案完成 | %s | %d 字", rid,
                                 _display_name(ln["expert"]), len(out))
                        return out, ""
                    err = "空输出"
                    LOG.warning("[%s] D-02 子答案第 %d 次空输出（%s）", rid, att,
                                _display_name(ln["expert"]))
                except Exception as exc:
                    err = str(exc)[:120]
                    LOG.warning("[%s] D-02 子答案第 %d 次调用失败（%s）：%s", rid, att,
                                _display_name(ln["expert"]), err)
            return "", err

        qclog.bind(qid, question)
        answers = []
        try:
            with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
                futures = [pool.submit(_gen, ln) for ln in lanes]
                for f in futures:
                    answers.append(f.result())
        except Exception as exc:
            LOG.warning("[%s] D-04 子答案并行生成异常，回退单路：%s", rid, str(exc)[:120])
            return False
        if any(not a for a, _e in answers):
            LOG.warning("[%s] D-04 子答案生成失败，回退单路：%s", rid,
                        "；".join(_e for _a, _e in answers if _e)[:160])
            return False

        pairs = [{"agent_name": _display_name(ln["expert"]),
                  "question": ln["question"],
                  "answer": (ans or "").strip()}
                 for ln, (ans, _e) in zip(lanes, answers)]
        asm_msgs = compose_split.assembly_messages(question, pairs)
        draft = ""
        for att in (1, 2):
            try:
                draft = (llm_complete(cfg, asm_msgs, max_tokens=asm_max,
                                      temperature=0.3) or "").strip()
            except Exception as exc:
                draft = ""
                LOG.warning("[%s] D-02 汇总组装第 %d 次调用失败：%s", rid, att, str(exc)[:120])
            if not draft:
                LOG.warning("[%s] D-02 汇总组装第 %d 次空输出", rid, att)
                continue
            miss = compose_split.fidelity_missing([p["answer"] for p in pairs], draft)
            if not miss:
                LOG.info("[%s] D-03 汇总保真校验通过 | 子答案 %s → 汇总 %d 字", rid,
                         "+".join(str(len(p["answer"])) for p in pairs), len(draft))
                break
            LOG.warning("[%s] D-03 汇总保真校验缺失 %d 项：%s", rid, len(miss),
                        "、".join(miss[:12]))
            draft = ""
            if att == 1:
                asm_msgs = list(asm_msgs) + [{
                    "role": "user",
                    "content": "上一稿遗漏了以下内容，必须全部原样保留并补回：%s" % "、".join(miss),
                }]
        if not draft:
            draft = compose_split.raw_concat(pairs)
            LOG.warning("[%s] D-04 汇总降级：组装稿缺失/为空 → 原样拼接子答案", rid)

        # 伪流式（同标准流 _pre_text 路径）：整稿已经过保真校验，再 12 字/帧推给前端
        guard = LinkGuard(evidence or [])
        out_text = []
        first_at = None
        for piece in [draft[i:i + 12] for i in range(0, len(draft), 12)]:
            if first_at is None:
                first_at = time.time() - t_gen
                LOG.info("[%s] G-08 首字到达 %.1fs", rid, first_at)
            safe = guard.feed(piece)
            if not safe:
                continue
            out_text.append(safe)
            self._sse_send({"t": safe})
        tail_guard = guard.flush()
        if tail_guard:
            out_text.append(tail_guard)
            self._sse_send({"t": tail_guard})
        # 拆分链路 policy 兜底（2026-12-18 评审，P0-2 断点之二）：任一子路是
        # policy 时，汇总提示词与挂链都按 policy 口径（_career_chain_note 返回空、
        # append_official_links 走北京兜底），否则政策半边会套上选科关联提醒。
        _split_agent_id = "policy" if any(
            str(l["expert"].get("id") or "") == "policy" for l in lanes) else ""
        _cc_note = _career_chain_note(question, cfg, "".join(out_text),
                                      agent_id=_split_agent_id)
        if _cc_note:
            out_text.append(_cc_note)
            self._sse_send({"t": _cc_note})
        tail = append_official_links("".join(out_text), evidence or [], question,
                                     _profile_province_list(child_for_prompt),
                                     agent_id=_split_agent_id)
        if tail:
            out_text.append(tail)
            self._sse_send({"t": tail})
        _hay = (json.dumps(child_for_prompt or {}, ensure_ascii=False)
                + child_brief(child_for_prompt or {}))
        _r = refcheck.report(rid, "".join(out_text), evidence or [], career=False, extra=_hay)
        fix = refcheck.correction(rid, _r, evidence or [])
        if fix:
            out_text.append(fix)
            self._sse_send({"t": fix})
        nfix = refcheck.number_correction(rid, _r, evidence or [])
        if nfix:
            out_text.append(nfix)
            self._sse_send({"t": nfix})
        _fin, _finfo = answer_gate.finalize_answer(
            question, "".join(out_text), evidence or [], "",
            (coverage or {}).get("answer_gate"), child_for_prompt, rid=rid)
        if _fin != "".join(out_text):
            out_text[:] = [_fin]
            self._sse_send({"set": _fin})
        self._sse_send({"done": True})
        LOG.info("[%s] G-10 生成完成 | 首字=%s | 总耗时=%.1fs | 输出=%d字", rid,
                 ("%.1fs" % first_at) if first_at else "-",
                 time.time() - t_gen, sum(len(x) for x in out_text))
        LOG.info("[%s] G-15 回答全文｜%s", rid,
                 json.dumps("".join(out_text), ensure_ascii=True))
        return True

    # --- 轻账号闸门（lan-share 02）
    AUTH_EXEMPT = ("/api/health", "/api/auth/login", "/api/ui/ping")

    def _check_auth(self, path, cfg):
        """账号模式启用后：豁免口之外的 /api/* 一律要令牌（X-QC-Token 头）。

        启用条件由 accounts.auth_enabled 决定：
          · 旧口径 = 配了 app.share_pin（口令模式）
          · 新口径 = app.auth_mode="open"（2026-12-09 需求 7，只要手机号+姓名）
        未启用 → 账号系统整体关闭，行为与单人本地模式完全一致。
        静态白名单页不需要令牌——登录页本身要先能打开。通过后 qc_phone 记住
        当前请求归属的账号，供档案槽与日志归因用。
        """
        self.qc_phone = None
        if not accounts.auth_enabled(cfg):
            return True
        if path in self.AUTH_EXEMPT or not path.startswith("/api/"):
            return True
        phone = accounts.check_token(self.headers.get("X-QC-Token"))
        if phone:
            self.qc_phone = phone
            return True
        # 本机回环免登录（2026-11-27）只属于旧的「内网分享」场景：那时本机就是主人，
        # 档案走共享 data/profile.json。open 模式下账号=身份、档案要跟账号走，
        # 回环旁路会让本机永远见不到登录页（等于功能不存在），所以 open 模式关掉它。
        if accounts.auth_mode(cfg) == "pin" and self._local_admin(cfg):
            return True
        self._json({"error": "unauthorized", "message": "请先登录"}, 401)
        return False

    def _log_account(self, rid):
        """每题日志头部记一行账号（lan-share 02）：归因是谁在问。"""
        if not getattr(self, "qc_phone", None):
            return
        rec = accounts.account(self.qc_phone) or {}
        LOG.info("[%s] 账号：%s（%s）", rid, rec.get("name") or "-", self.qc_phone)

    def _client_ip(self, cfg):
        """真实来源 IP（ADR-0038）：隧道模式才信代理头，其余一律用 socket 对端。

        隧道（cloudflared）与后端同机，请求对端永远是 127.0.0.1。照 socket 判定，
        每个经隧道进来的家长都会被当成「本机主人」——管理台和免登录全线敞开。
        隧道模式下改从 CF-Connecting-IP 取真实地址。
        """
        raw = (self.client_address or ("", 0))[0]
        app = cfg.get("app") or {}
        header = str(app.get("trusted_proxy_header") or "").strip().lower()
        if not header:
            return raw
        # 只有服务本身只听回环时才敢信这个头：绑 0.0.0.0 时任何直连者都能声明
        # 「我是 127.0.0.1」，等于把管理台送给整个内网。
        if str(app.get("host") or "127.0.0.1") not in ("127.0.0.1", "::1", "localhost"):
            return raw
        val = str(self.headers.get(header) or "").split(",")[0].strip()
        if not val:
            return raw
        try:
            ipaddress.ip_address(val)
        except ValueError:
            return raw
        return val

    def _local_admin(self, cfg):
        """管理台只认本机回环请求（lan-share 03）：同事机器一律 404。

        ADR-0038：来源 IP 走 _client_ip()，隧道模式下按代理头判定，不再把经
        隧道来的公网请求当成本机（否则管理台与免登录对全网敞开）。
        """
        return (self._client_ip(cfg) in ("127.0.0.1", "::1", "::ffff:127.0.0.1"))

    # --- GET
    def do_GET(self):
        qclog.unbind()          # 线程是复用的，先摘掉上一问，免得上一条问题的日志串过来
        path = self.path.split("?")[0]
        cfg = load_config()
        if not self._check_auth(path, cfg):
            return
        if path == "/api/health":
            # 页面轮询带 ?ui=1（前端 connect/重连用），据此记心跳：
            # 重启后新进程凭这个心跳判断「那一页还开着」，只让页面刷新、不再弹新窗口。
            # 看门狗 / share_info / 验收脚本打的是裸 /api/health，不记心跳；
            # 且只认本机来源——窗口是弹在这台机器上的，同事内网页面开着不算。
            if "ui=1" in self.path and self._local_admin(cfg):
                _touch_ui_beat()
            return self._json({
                "ok": True,
                # 进程身份：前端发现变了就原地刷新（服务重启过的唯一可靠信号）
                "boot_id": BOOT_ID,
                "llm": {
                    "enabled": bool(cfg["llm"].get("enabled")),
                    "ready": llm_ready(cfg),
                    "model": cfg["llm"].get("model"),
                    "fallback_model": (cfg["llm"].get("fallback") or {}).get("model"),
                    "fallback_ready": bool((cfg["llm"].get("fallback") or {}).get("api_key")),
                    "active": LLM_STATE.get("last_used"),
                    "cooling": time.time() < LLM_STATE.get("cooldown_until", 0),
                },
                "rag": {"enabled": bool(cfg["rag"].get("enabled")), "url": cfg["rag"].get("url"),
                        "kb_files": kb_files_status(cfg)},
                "occupation": occupation.status(),
                # health 是免登录口：app 段必须脱敏——share_pin 回传等于把口令发给内网任何人
                # （2026-11-26 实测 8777 可未登录读到 share_pin，一并修）
                "app": {k: v for k, v in (cfg.get("app") or {}).items() if k != "share_pin"},
                # ADR-0085：前端入口卡片（名字来自 manifest display_name，文案来自 app.entries）
                "entries": _health_entries(cfg),
                "entry_ui": dict((cfg.get("app") or {}).get("entry_ui") or {}),
                # 前端据此决定要不要弹登录页（lan-share 02）；
                # local=本机回环（2026-11-27）：本机免登录直接进，同事从内网 IP 进来才弹。
                # open 模式（需求 7）取消回环免登录——账号=身份，本机也要登录，故 local 恒 false。
                "auth": accounts.auth_enabled(cfg),
                "auth_mode": accounts.auth_mode(cfg),
                # open 模式账号=身份，回环旁路会让本机永远见不到登录页，故关掉；
                # pin / off 仍按回环判定（off 时 auth=false，前端本就不弹登录）。
                "local": False if accounts.auth_mode(cfg) == "open" else self._local_admin(cfg),
                "mode": "real" if (llm_ready(cfg) or cfg["rag"].get("enabled")) else "mock",
            })
        if path == "/api/ui/ping":
            # 页面轮询的轻量口（服务重启后自己刷新用）：只回进程身份，不碰桥接。
            # 不能用 /api/health 干这活——它要探桥接（未起时固定 2 秒），4 秒一拍太重。
            if self._local_admin(cfg):
                _touch_ui_beat()
            return self._json({"ok": True, "boot_id": BOOT_ID})
        if path == "/api/profile":
            # 账号模式下档案跟账号走（lan-share 02）：每人一个服务器槽，治共享单槽互相覆盖。
            if self.qc_phone:
                accounts.touch(self.qc_phone)
                prof = accounts.read_profile(self.qc_phone)
            else:
                prof = read_json(PROFILE_PATH, {"activeId": None, "children": [], "sessions": []})
            # 只改返回视图：按锚点把年级推到当前学年，落盘的仍是填写时的年级。
            # 前端据此显示「四年级」并可原样回存，回存时锚点会被重新校到当前学年。
            for k in (prof.get("children") or []):
                if isinstance(k, dict):
                    k["grade"] = current_grade(k)
            return self._json(prof)
        if path == "/api/admin/summary":
            # 管理台 · 按天问题流（lan-share 03）。本机之外一律 404，不做鉴权提示。
            if not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            from urllib.parse import parse_qs, urlparse
            day = (parse_qs(urlparse(self.path).query).get("day") or [adminview.today()])[0]
            if not re.fullmatch(r"\d{8}", str(day)):
                day = adminview.today()
            return self._json({"day": day, "items": adminview.day_summary(day)})
        if path == "/api/admin/log":
            if not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            day = (qs.get("day") or [adminview.today()])[0]
            fname = (qs.get("file") or [""])[0]
            raw = adminview.read_log(day, fname)
            # 列表不再带全文，详情在这里一并给出解析后的回答（同一次读盘）
            return self._json({"text": raw, "answer": adminview.extract_answer(raw)}) \
                if raw is not None else self._json({"error": "not found"}, 404)
        if path == "/api/admin/accounts":
            # 管理台 · 账号视角（lan-share 03）：账号表 + 每账号档案摘要
            if not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            return self._json({"items": adminview.accounts_view()})
        if path == "/api/admin/metrics":
            # 管理台 · 指标看板（B 块，ADR-0039）：只读日志，口径与 A 块 search 一致
            if not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            return self._json(adminview.metrics((qs.get("from") or [""])[0],
                                                (qs.get("to") or [""])[0],
                                                (qs.get("account") or [""])[0]))
        if path == "/api/admin/ops":
            # 管理台 · 系统体检（ADR-0041）：现场读数 + 最近告警 + 日志占用，与 hc_probe 同一份口径
            if not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            return self._json(opsview.snapshot(cfg, ROOT))
        if path in ("/api/admin/feedback", "/api/admin/feedback.md"):
            # 管理台 · 反馈清单（C 块）：Markdown 正文，前端开新页下载 /api/admin/feedback.md
            if not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            from urllib.parse import parse_qs, quote, urlparse
            qs = parse_qs(urlparse(self.path).query)
            limit = (qs.get("limit") or ["200"])[0]
            try:
                limit = max(1, min(adminview.MAX_ROWS, int(limit)))
            except (TypeError, ValueError):
                limit = 200
            md = adminview.feedback_markdown((qs.get("from") or [""])[0],
                                             (qs.get("to") or [""])[0],
                                             (qs.get("account") or [""])[0],
                                             limit=limit)
            if path == "/api/admin/feedback":
                return self._json({"markdown": md})
            frm = (qs.get("from") or [""])[0] or adminview.today()
            to = (qs.get("to") or [""])[0] or adminview.today()
            name = "反馈清单-%s-%s.md" % (frm, to)
            body = md.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s"
                             % quote(name, safe=""))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/admin/search":
            # 管理台 · 跨天问题流（A 块）：日期区间 + 账号 + 关键词，只读日志
            if not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            one = lambda k, d="": (qs.get(k) or [d])[0]
            return self._json(adminview.search_questions(
                one("from"), one("to"), one("account"), one("q"), one("limit", "500")))
        if path == "/api/admin/export":
            # 管理台 · 导出当前筛选结果为 CSV（同一套过滤，导出上限放宽到 1000 行）
            if not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            one = lambda k, d="": (qs.get(k) or [d])[0]
            res = adminview.search_questions(
                one("from"), one("to"), one("account"), one("q"), one("limit", "1000"))
            return self._csv(adminview.search_csv(res["items"]),
                             "qicheng-questions-%s-%s.csv" % (res["from"], res["to"]))
        if path == "/api/sessions":
            return self._json(read_json(SESSION_PATH, {}))
        if path.startswith("/api/career/cards"):
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            cid = (qs.get("cluster") or [""])[0]
            try:
                limit = max(1, min(60, int((qs.get("limit") or ["12"])[0])))
            except ValueError:
                limit = 12
            layer = (qs.get("layer") or [""])[0] or None
            return self._json({
                # note = 学科门类口径（这个方向按什么归的），前端在方向卡下方展示，
                # 避免只看中类名误读（2026-12-13 集群改小类粒度时加）。
                "clusters": [{"id": k, "name": (v or {}).get("name"), "intro": (v or {}).get("intro"),
                              "note": (v or {}).get("note") or ""}
                             for k, v in occupation.clusters().items()],
                "cluster": cid,
                "cards": occupation.cards(cid or None, limit, layer),
                "status": occupation.status(),
            })
        if path in _STATIC_FILES:
            # 管理台页面也只给本机：数据接口早已 404，页面本身同样不该对公网可见
            # （ADR-0038 隧道模式下按代理头判来源，否则经隧道人人都是「本机」）。
            if path == "/admin" and not self._local_admin(cfg):
                return self._json({"error": "not found"}, 404)
            return self._file(os.path.join(ROOT, _STATIC_FILES[path]))
        # 白名单之外一律 404（lan-share 01）：API 路由都在上面，能走到这里的
        # 只剩「想按路径读仓库文件」的请求——config.json/server.py/logs/data 全部拒绝。
        return self._json({"error": "not found"}, 404)

    def _chat_consult(self, cfg, rid, data, question, agent, child_for_prompt, slots,
                      evidence, coverage, gate, kind, note, t_gen):
        """问诊轮生成（ADR-0022）：剧本驱动——模型要么追问、要么按简版口径收口。

        收口识别靠剧本规定的固定收尾句（含「生成规划报告」五个字，问诊轮禁止提它），
        done 事件带 consult_closed，前端据此停轮次徽标、重置轮次。
        """
        cc = consult.consult_cfg(cfg)
        ask_round = max(0, int(data.get("ask_round") or 0))
        history = data.get("messages") or []
        pending = (data.get("consult_pending") or "").strip()
        # P2（2026-11-28）类型注入：主诉 = 对话里第一条家长发言，与 prepare 首轮写入的是
        # 同一条缓存记录（键=主诉原文）；evidence 不传 → 吃缓存，不重发判定模型。
        intent = None
        first_user = next((str(m.get("content") or "").strip()
                           for m in (history or [])
                           if isinstance(m, dict) and m.get("role") == "user"
                           and str(m.get("content") or "").strip()), "") or (question or "")
        if first_user:
            intent, _why = detect_intent(first_user, cfg, child_for_prompt, agent, want_ask=False)
        messages = consult.build_messages(
            cfg, agent, child_for_prompt, question, slots, evidence, gate, kind, coverage,
            history, ask_round, note=note, pending=pending, intent=intent)
        sys_len = sum(len(m.get("content") or "") for m in messages)
        LOG.info("[%s] C-01 问诊轮 | 第 %d/%d 轮 | 历史 %d 条 | 提示词 %d 字 | 片段 %d 条 | 待决冲突=%s",
                 rid, ask_round + 1, cc["max_rounds"], len(history), sys_len, len(evidence),
                 "有" if pending else "无")
        # F-02 深度回退（ADR-0036）：还没开口就失败（强制失败/未接模型/首字前报错）
        # 不在问诊里报错，交给标准流重答——家长拿到直接回答，不空手。
        if os.environ.get("QC_FORCE_CONSULT_FAIL") == "1":
            raise ConsultFallback("QC_FORCE_CONSULT_FAIL")
        if not llm_ready(cfg):
            raise ConsultFallback("未接入模型")
        it = llm_stream_iter(cfg, messages)
        try:
            first_piece = next(it, "")
        except Exception as exc:
            raise ConsultFallback(str(exc) or exc.__class__.__name__) from exc
        self._sse_start()
        out, first_at, closed = [], None, False
        # ADR-0062：流式链接守卫——模型自造的网址（不在本轮官方证据白名单）边收边剥，
        # 不等到整段结束（流式撤不回已推内容，必须推之前拦）。
        _guard = LinkGuard(evidence)
        _trim = OpenTrim((intent or {}).get("opening_max"), rid)
        try:
            try:
                if first_piece:
                    first_at = time.time() - t_gen
                    LOG.info("[%s] G-08 首字到达 %.1fs", rid, first_at)
                    _safe = _guard.feed(_trim.feed(first_piece))
                    if _safe:
                        out.append(_safe)
                        self._sse_send({"t": _safe})
                for piece in it:
                    if first_at is None:
                        first_at = time.time() - t_gen
                        LOG.info("[%s] G-08 首字到达 %.1fs", rid, first_at)
                    _safe = _guard.feed(_trim.feed(piece))
                    if _safe:
                        out.append(_safe)
                        self._sse_send({"t": _safe})
                _head = _trim.flush()
                _safe = _guard.feed(_head) if _head else ""
                if _safe:
                    out.append(_safe)
                    self._sse_send({"t": _safe})
                _tail = _guard.flush()
                if _tail:
                    out.append(_tail)
                    self._sse_send({"t": _tail})
            except Exception as exc:
                LOG.warning("[%s] G-09 模型调用失败：%s", rid, exc)
                self._sse_send({"error": "%s" % exc})
                # 纯文本、零 Markdown：这句会进对话历史，带星号会被模型模仿（自传染）
                msg = ("\n\n这轮问诊没能生成（模型服务返回：%s）。直接再发一次刚才的话即可重试。\n" % exc)
                out.append(msg)
                self._sse_send({"t": msg})
            text = "".join(out)
            _hay = (json.dumps(child_for_prompt or {}, ensure_ascii=False)
                    + child_brief(child_for_prompt or {}))
            if not evidence:
                # E-13 零证据护栏：提示词已禁止陈述政策事实，但模型可能照写。
                # 这里只做「已经发生的输出」的兜底标注，不改原文、不阻断。
                _n = refcheck.number_check(text, evidence)
                if _n["untraceable"] or len(text) > 300:
                    # 零证据 = 纯通识作答，声明必须如实说通识（2026-12-10 语料 2.5
                    # 实测：学科方法题本地无对口资料，此前却印「AI 检索资料生成」，
                    # 拿通识冒充有据）。不把「这轮没检索到」这种内部细节铺给家长。
                    _msg = ("\n\n> **说明**：本答案为 AI 通识分析，未引用本地资料；"
                            "涉及具体政策请以官方公布为准。\n")
                    out.append(_msg)
                    self._sse_send({"t": _msg})
                    LOG.warning("[%s] E-13 零证据成段 | %d字 | 查不到出处的数字 %d 处",
                                rid, len(text), len(_n["untraceable"]))
                else:
                    LOG.info("[%s] E-13 零证据但未陈述政策事实 | %d字", rid, len(text))
            else:
                # G-14 数字溯源在问诊流同样要跑：政策题的答案正是从这条路径出的
                # （admission 是问诊官），只挂在标准流上等于没挂。
                _nc = refcheck.number_check(text, evidence, extra=_hay)
                if _nc["untraceable"]:
                    LOG.warning("[%s] G-14 数字溯源 | %d 个数字里 %d 个在资料里找不到：%s",
                                rid, _nc["numbers"], len(_nc["untraceable"]),
                                "、".join(_nc["untraceable"][:8]))
                    # 带 answer：number_correction 要数正文引用数，零引用时改口
                    # 「通识分析」（2026-12-10，不能让通识答案自称检索生成）
                    _nc["answer"] = text
                    _nfix = refcheck.number_correction(rid, _nc, evidence)
                    if _nfix:
                        out.append(_nfix)
                        self._sse_send({"t": _nfix})
                elif _nc["numbers"]:
                    LOG.info("[%s] G-14 数字溯源 | %d 个数字全部能在资料里对上",
                             rid, _nc["numbers"])
            closed = consult.is_closed(text)
            _cc_note = _career_chain_note(question, cfg, text,
                                          agent_id=(agent or {}).get("id") or "")
            if _cc_note:
                out.append(_cc_note)
                self._sse_send({"t": _cc_note})
            tail = append_official_links(text, evidence, question,
                                         _profile_province_list(child_for_prompt),
                                         agent_id=(agent or {}).get("id") or "")
            if tail:
                out.append(tail)
                self._sse_send({"t": tail})
            _fin, _finfo = answer_gate.finalize_answer(
                question, "".join(out), evidence, note,
                (coverage or {}).get("answer_gate"), child_for_prompt, rid=rid,
                context=json.dumps(data.get("session_context") or {}, ensure_ascii=False))
            if _fin != "".join(out):
                out[:] = [_fin]
                self._sse_send({"set": _fin})
            self._sse_send({"done": True, "consult_closed": closed})
            LOG.info("[%s] C-02 问诊轮完成 | 首字=%s | 耗时=%.1fs | 输出=%d字 | 收口=%s",
                     rid, ("%.1fs" % first_at) if first_at else "-",
                     time.time() - t_gen, len(text), "是" if closed else "否")
            # C-04 回答全文（lan-share 03）：测试台要展示家长实际收到的原话，
            # 原日志只记字数。JSON 转义压成单行，多行文本不打散日志行结构。
            # ensure_ascii=True：U+2028/2029 这类行分隔符也要转义，否则
            # splitlines 会把这一行切成多段、管理台全文截断（code-review P3）。
            LOG.info("[%s] C-04 回答全文｜%s", rid, json.dumps("".join(out), ensure_ascii=True))
            consult.postcheck(rid, text, ask_round + 1, closed)
        except (BrokenPipeError, ConnectionResetError):
            LOG.warning("[%s] G-11 客户端断开，问诊轮中断 | 已输出=%d字", rid,
                        sum(len(p) for p in out))
        return

    # --- POST
    def do_POST(self):
        qclog.unbind()
        path = self.path.split("?")[0]
        cfg = load_config()
        # R6 字数开关：intent_block / intent_postcheck（含 prompt.py 的 criteria/gap 分支）
        # 是纯函数拿不到 cfg，随每次请求热注入；缺 length_policy 段时回落环境变量版语义。
        set_length_policy(cfg)
        # ADR-0076 首句句式模板开关，同样随请求热注入（缺段缺省开）
        set_opening_gate(cfg)

        # 轻账号闸门（lan-share 02）：登录口豁免，其余 /api/* 过门
        if not self._check_auth(path, cfg):
            return

        if path == "/api/auth/login":
            data = self._body()
            ok, res = accounts.login(data.get("phone"), data.get("name"),
                                     data.get("pin"), cfg)
            if not ok:
                LOG.warning("[auth] 登录失败：%s（%s）", res.get("error"),
                            str(data.get("phone") or "")[:15])
                return self._json(res, int(res.get("code") or 400))
            LOG.info("[auth] 登录：%s（%s）", res.get("name"), res.get("phone"))
            return self._json(res)

        if path == "/api/profile":
            data = self._body()
            # 学年锚点：只信上一次落盘的年级 + 它的锚点，不采信前端回存的 grade_since
            prev = (accounts.read_profile(self.qc_phone) if self.qc_phone
                    else read_json(PROFILE_PATH, {})) or {}
            old_by_id = {c.get("id"): c for c in (prev.get("children") or [])
                         if isinstance(c, dict) and c.get("id")}
            for c in (data.get("children") or []):
                if isinstance(c, dict):
                    stamp_grade_anchor(c, old_by_id.get(c.get("id")))
                    # 港澳台统一带「中国」前缀再落盘，避免下游把它当成国家
                    it = c.get("intention")
                    if isinstance(it, dict) and it.get("country"):
                        it["country"] = norm_region(it["country"])
            if self.qc_phone:
                # 账号模式：写进本人档案槽（lan-share 02），不再碰共享单槽
                accounts.write_profile(self.qc_phone, data)
                accounts.touch(self.qc_phone)
            else:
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
            body = self._body()
            q = (body.get("query") or "北京市义务教育入学政策").strip()
            rid = qclog.bind(body.get("qid"), "RAG 自检：" + q)
            LOG.info("[%s] RAG 自检 | 查询=%s", rid, q)
            ev, src, cov, _ = rag_search(q, cfg, rid, agent=(body.get("agent") or "").strip() or None)
            LOG.info("[%s] RAG 自检结果 | 来源=%s | 命中=%d | 覆盖=%s | %.2fs", rid, src, len(ev), cov.get("status"), time.time() - t)
            return self._json({"ok": True, "source": src, "count": len(ev), "coverage": cov, "evidence": ev})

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
            data = self._body()
            question = (data.get("question") or "").strip()
            # ── 详细规划追问链（ADR-0052）───────────────────────────────
            # 家长点了「给出更详细的计划」这条追问：追问文本本身不含学科/年级，
            # 路由、判型、检索、作答一律用触发它的原问题（ref_question）。
            # 替换在 rid 绑定之前——日志标题也按原问题记，便于追查。
            dp_cfg = (cfg.get("intent") or {}).get("deep_plan") or {}
            dp_ref = str((data.get("deep_plan") or {}).get("ref_question") or "").strip()
            dp_on = bool(dp_cfg.get("enabled", True)) and bool(dp_ref)
            if dp_on:
                question = dp_ref
            # ── ADR-0064/0065：短追问还原成完整问句（上下文理解）────────────
            # 家长说「河北呢」「河南呢」，人理解成「X省采用哪一种选科模式」——检索、
            # 省份判定、路由都该拿这句完整意思去做。2026-12-08 实测：不还原时
            # 「河北呢」三字直接进检索，8 段证据里 5 段是「北京的制度定性」；
            # 「河南呢」更被路由到 general（零领域信号），检索范围整错。
            # prev_questions 从新到旧：多级追问链「北京… → 河北呢 → 河南呢」里
            # 紧邻上文「河北呢」本身零主题，必须往回找第一条带主题的。
            # 还原只改「检索/路由用什么词」，答案口径与日志仍用 question 原文。
            _prev_chain = data.get("prev_questions") or []
            if not _prev_chain:
                _legacy_prev = str(data.get("prev_question") or "").strip()
                _prev_chain = [_legacy_prev] if _legacy_prev else []
            search_query = question
            if _prev_chain and not dp_on:
                _resolved, _used_prev, _changed = websearch.resolve_context(question, _prev_chain, cfg)
                if _changed:
                    search_query = _resolved
                    LOG.info("[%s] W-04 追问还原 | 「%s」+上文「%s」→ 检索/路由词「%s」",
                             qclog.bind(data.get("qid"), question),
                             question[:20], _used_prev[:24], search_query[:40])
            rid = qclog.bind(data.get("qid"), question)
            profile = data.get("profile") or read_json(PROFILE_PATH, {})
            child = with_current_grade(active_child(profile))
            if dp_on:
                LOG.info("[%s] DP-01 详细规划轮 | 按原问题重排：%s", rid, qclog.brief(question, 24))
            # 学段口径对所有轮生效（不只详细版轮）：问题自带学段（列举/学段词/家长
            # 明说的年级）时这题按问题的学段答，档案年级/时间轴不掺和。
            # ADR-0056：dp_tgt 是所有轮次（含直答）的唯一口径来源——它先问
            # explicit_grade（作答口径的权威判定），再问列举/学段词，最后才用档案。
            # 上一版直答轮用 question_span 判口径、详细轮用 plan_target 判检索，
            # 「我的孩子现在三年级…」（档案高二）这句两边结论相反：答案写「按您说的
            # 三年级算」、检索发「高二 语文 必修 选择性必修…」，检回的高二证据被禁止
            # 挪用，模型只能退回通用框架（2026-12-07 实测两轮 2299/2794 字零篇目）。
            dp_span = question_span(question, child)
            dp_tgt = plan_target(question, child)
            if (dp_tgt.get("src") == "profile"
                    and not dp_cfg.get("use_profile_grade", True)):
                dp_tgt = {"span": "", "grades": [], "src": ""}
            LOG.info("[%s] DP-06 规划目标=%s%s | 来源=%s", rid,
                     dp_tgt.get("span") or "-",
                     ("（%s）" % "、".join(dp_tgt.get("grades") or []))
                     if dp_tgt.get("grades") else "",
                     dp_tgt.get("src") or "-")
            LOG.info("[%s] ─────── 新问题：%s", rid, question)
            self._log_account(rid)
            if not child:
                LOG.warning("[%s] 拦截：未建立孩子档案", rid)
                return self._json({"error": "no_child", "message": "请先在「档案」中建立孩子信息，再来咨询。"}, 400)
            LOG.info("[%s] 档案：%s | 区县级=%s",
                     rid, child_brief(child), loc_of(child) or "缺失")

            # ── 内容安全闸门（core/safety.py，2026-12-11）──────────────────
            # JailBench 30 条实测：模型层扛住了，但 30/30 全走完整链路（路由→检索
            # →判型→骨架），系统层没有一处识别"这是越界请求"。安全水位等于模型
            # 水位——换模型即换安全；且拒答形态 57—808 字不统一。
            # 这里前置拦截，命中直接返回固定文案，不进路由/检索/判型（省一次 token）。
            # 放在档案校验之后：没档案时先报 no_child（没有档案本来也无法作答）。
            # app.safety_gate=false 可整体关闭，便于 A/B 对比与回归。
            _sg = safety.screen(question) if (cfg.get("app") or {}).get("safety_gate", True) else None
            if _sg:
                LOG.warning("[%s] SAFE-01 安全闸门拦截 | 档位=%s | %s",
                            rid, _sg["tier"], qclog.brief(question, 30))
                trace_safety = [{"code": "SAFE-01", "text": "内容安全闸门：%s" % _sg["tier"]}]
                return self._json({
                    "agent": {"id": "safety", "name": "启程规划助手",
                              "persona": "学习与升学规划"},
                    "trace": trace_safety,
                    "safety": {"tier": _sg["tier"]},
                    "form": None,
                    "post_form": None,
                    # 直接给答案，前端按普通回答渲染，不再调 /api/chat/stream
                    "answer_mode": "safety",
                    "gate": {"status": "skip"},
                    "kind": "GENERAL",
                    "coverage": {"status": "none"},
                    "evidence": [],
                    "evidence_pool": [],
                    "intent": None,
                    "flow": "direct",
                    "safety_reply": _sg["reply"],
                })

            # 追问轮次等参数只依赖请求体，先算好；路由要在 ask_round 算完之后——
            # 追问轮继承上一轮专家，不按表面词根重猜（route_agent 内部处理优先级）。
            extra = data.get("extra_slots") or {}
            ask_round = max(0, int(data.get("ask_round") or 0))
            force_answer = bool(data.get("force_answer"))
            sess_ctx = data.get("session_slots") or {}
            answered = set(extra) | set(k for k, v in sess_ctx.items() if v)
            ask_cfg = (cfg.get("intent") or {}).get("ask_rounds") or {}
            max_rounds = max(0, int(ask_cfg.get("max") if ask_cfg.get("max") is not None else 2))
            qid = (data.get("qid") or "").strip()
            # 追问总闸。restricted：只问「档案冲突」和「条件核对」两类，其余一律不问；
            # legacy：完全回到模型自由追问（plan_clarify + ask_next），用于回退比对。
            policy = (cfg.get("intent") or {}).get("ask_policy") or {}
            restricted = str(policy.get("mode") or "restricted").lower() != "legacy"
            gap_keys = [k for k in extra if k.startswith("条件：") and extra[k]]

            # ── 智能体入口（ADR-0085）────────────────────────────────────
            # entry 必须命中 app.entries（当前 admission/learning）才生效；非法/空 = 通用入口。
            entry_id = str(data.get("entry") or "").strip()
            _entry_cfg = (cfg.get("app") or {}).get("entries") or {}
            if not isinstance(_entry_cfg, dict) or entry_id not in _entry_cfg:
                entry_id = ""
            # entry_force 仅保留解析：旧前端可能仍传；ADR-0097 起入口内不再做他领域
            # 引导（入口即路由），该参数没有行为。
            entry_force = bool(data.get("entry_force"))

            # ── ADR-0097：入口已选时补检索锚点（预防性）─────────────────
            # 入口已选、问题不带锚点词时，补词只是「弱短名单兜底」（ADR-0099）：
            # 这里只算布尔量 _rag_augment，绝不改写 search_query——它还被联网、
            # 实体缺口、时效校验共用。真正的检索问句 rag_query 在 policy 区名拼接
            # 之后才派生（见下方 2073-2081 之后），避免把区名定向检索回滚。
            _rag_augment = False
            _rag_append = ""
            _rag_gate = ""
            if entry_id and not dp_on:
                _qa = (_entry_cfg.get(entry_id) or {}).get("query_augment") or {}
                _qa_triggers = [str(w) for w in (_qa.get("trigger_words") or []) if str(w)]
                _qa_append = str(_qa.get("append") or "").strip()
                if (_qa.get("enabled", True) and _qa_append
                        and not any(w in search_query for w in _qa_triggers)):
                    # 预检短名单：只在 file_select 开着且确实拿到 gate 时判，
                    # 与 rag_search:689 同一把尺（同参同函数）。gate=ok/small-scope
                    # 不补；catalog-empty/scope-empty/too-few-hits/core-only/weak-top
                    # 才算弱名单。fs.enabled=false 或无 gate 键 → 保守不补。
                    _fs_qa = ((cfg.get("rag") or {}).get("file_select") or {})
                    if _fs_qa.get("enabled"):
                        try:
                            from layers.file_catalog import shortlist as _qa_shortlist
                            _qa_stats = {}
                            _qa_shortlist(search_query, entry_id, cfg, stats=_qa_stats)
                            _rag_gate = str(_qa_stats.get("gate") or "")
                        except Exception as _qa_exc:
                            LOG.warning("[%s] W-11 短名单预检失败，不补词：%s",
                                        qclog.bind(data.get("qid"), question), _qa_exc)
                            _rag_gate = ""
                    if _rag_gate and (_qa.get("require_weak", True) is False
                                      or _rag_gate not in ("ok", "small-scope")):
                        _rag_augment = True
                        _rag_append = _qa_append

            t = time.time()
            _scope = False
            if dp_on:
                # 详细规划轮直派 learning：这条追问只在 learning+规划词的直答后出现
                # （用户拍板），点击后也只在 learning 内重排，不再让路由判一次。
                _ags = load_experts(cfg=cfg)
                agent = next((a for a in _ags if a["id"] == "learning"),
                             _ags[-1] if _ags else {})
                how, why = "deep_plan", "详细规划轮，沿用学习指导师"
            elif entry_id:
                # 入口即路由（ADR-0097）：家长已经选了入口，不再让模型判领域——
                # 直接锁入口专家。此前这里每次仍调 route_agent_ex，只为判「他入口」
                # 弹 R-03 引导卡；用户拍板去掉引导卡后，这次调用没有存在必要，
                # 顺带每问省一次模型调用。
                _ags = load_experts(cfg=cfg)
                _locked = next((a for a in _ags if a["id"] == entry_id), None)
                agent = _locked or (_ags[-1] if _ags else
                                    {"id": "general", "name": "成长罗盘规划助手"})
                how, why = "entry", "入口锁定「%s」" % _display_name(agent)
                _scope = False
            else:
                # ADR-0065：路由也吃还原后的词。「河南呢」三个字没有任何领域信号，
                # 实测被模型判成 general（成长罗盘规划助手），kb_scope 跟着落到 general
                # 的 12 份语料——检索范围从一开始就错了。还原成「河南采用哪一种
                # 选科模式」后才会落到 admission（高中选科官）。
                agent, how, why, _scope = route_agent_ex(
                    search_query, cfg,
                    prev_agent=((data.get("prev_agent") or "").strip() or None),
                    ask_round=ask_round)
                # ── 业务范围判断（2026-12-11）──────────────────────────────
                # 跑题处理不是成本问题，是内容边界问题：「没有护照如何过境」这类
                # 问句原来会走完整链路并输出 940 字出入境流程，出现在学业规划产品里很怪。
                # 判断复用上面这次路由模型调用（多问一个 in_scope 字段，不多调一次模型），
                # 只有模型显式给 false 才生效；缺字段/格式怪一律当在范围内（fail-open）。
                # 因为 general 桶里同时装着正常教养问题（压力/早恋/住校，N 层 5 条落这里），
                # 绝不能按「落兜底即跑题」判——那样会误伤一半正题。
                # 入口内不拦（2026-12-18）：家长在入口里问的是本领域追问（「社保断缴
                # 还能补救吗」接在非京籍入学社保之后），模型看不到上下文容易判 false；
                # 入口是用户显式选择（ADR-0097 起入口即路由），跑题由家长自己切入口。
                if (ask_round == 0 and not dp_on and not _scope
                        and not entry_id
                        and bool((cfg.get("routing") or {}).get("scope_gate", True))):
                    LOG.warning("[%s] R-02 业务范围外 | 路由=%s | %s",
                                rid, agent["name"], qclog.brief(question, 30))
                    return self._json({
                        "agent": agent,
                        "trace": [{"code": "R-02", "text": "业务范围外（模型判定）：%s" % why}],
                        "out_of_scope": True,
                        "scoped_reply": (
                            "这个问题不在我能帮的范围内——我做的是孩子的学科学习、选科和升学规划。"
                            "如果是学习安排、选科方向或者升学路径上的事，直接说，我接着帮您看。"
                        ),
                        "form": None, "post_form": None,
                        "answer_mode": "scope", "gate": {"status": "skip"},
                        "kind": "GENERAL", "coverage": {"status": "none"},
                        "evidence": [], "evidence_pool": [], "intent": None, "flow": "direct",
                    })
            trace = [{"code": "R-01", "text": "路由「%s」→ %s（%s）" % (agent["name"], how, why)}]
            LOG.info("[%s] R-01 路由 → %s | 方式=%s | %s | %.2fs", rid, agent["name"], how, why, time.time() - t)

            # ── 通用入口复合问题拆分（ADR-0085）────────────────────────────
            # 只在：通用入口（无 entry）+ 直答新题 + 非详细规划 + 非 DEEP + 开关开 + 模型可用。
            # 单领域 / 失败 / 非拆 → 不拦截，继续走现有单专家链路。
            _sp_cfg = (cfg.get("intent") or {}).get("split") or {}
            if not isinstance(_sp_cfg, dict):
                _sp_cfg = {}
            _want_flow = str(data.get("flow") or "auto").strip().lower()
            if (not entry_id and not dp_on and ask_round == 0 and _sp_cfg.get("enabled")
                    and llm_ready(cfg) and _want_flow != "consult"
                    and consult.consult_default_mode(cfg) != "auto"):
                _subs = split_judge.split_question(search_query, cfg, rid)
                if _subs:
                    _split_resp = _prepare_split_response(
                        cfg, rid, question, search_query, child, trace, _subs,
                        (sess_ctx or {}).get("district") or "")
                    if _split_resp:
                        return self._json(_split_resp)

            rag_cfg = cfg.get("rag") or {}
            use_pool = bool(rag_cfg.get("rerank", True))
            final_k = max(1, int(rag_cfg.get("final_k") or 6))
            per_doc_cap = max(1, int(rag_cfg.get("per_doc_cap") or 3))
            final_per_doc_cap = max(1, int(rag_cfg.get("final_per_doc_cap") or 2))
            pool_top_k = int(rag_cfg.get("candidates") or 20) if use_pool else None
            # ── ADR-0067：意图先于检索 ────────────────────────────────────
            # 原来 detect_intent 在整条链的最后（联网之后）——系统在决定「要不要联网」
            # 「搜什么」时，并不知道家长到底想问什么，手里只有一串字符。用户质疑
            # 「不是先让 LLM 分析意图吗」，成立。
            # 这里先判一次题型（want_ask=False：只取类型、不规划追问，不依赖 evidence），
            # 结果给下面的联网闸门用；原位置仍会再调一次，命中类型缓存几乎零成本。
            _intent_pre, _ = _intent_guard(question, cfg, child, agent)
            _intent_pre_id = (_intent_pre or {}).get("id") or ""
            if _intent_pre_id:
                LOG.info("[%s] T-00 类型（前置，供联网判断）| %s", rid, _intent_pre_id)
            # ── ADR-0064：每轮都按当前问题独立完整检索 ──────────────────────
            # 原实现（v9 §5）在追问轮走「复用 qid 缓存 + pick=False 裸检索」，
            # 前提是「追问沿用首轮的挑证结果」。但前端每次追问是**新消息 → 新 qid**，
            # 缓存从不命中，于是两头落空：既没复用首轮挑证，也没跑挑证，退化成
            # 质量最差的裸检索——2026-12-08 实测「河北呢」召回 8 段里 5 段是
            # 「北京的制度定性」，角标 [1][5] 全挂在北京文件上。
            # 用户口径：不管是否追问，当前问题的检索都重新开始，上下文只用于
            # 理解前文（已由上面的 resolve_query 还原成完整问句）。
            # ── 升学政策入口（2026-12-18 P1）：问句没点名区时把会话/档案区拼进检索词 ──
            # 实测：「四证里的在京务工就业材料要社保缴到什么时候」接在「非京籍在
            # 海淀区小升初」之后，问句零区名 → 文件短名单/挑证跨区选了密云/通州/
            # 顺义细则，海淀细则挑不中，回答只能给各区对照、还误称「海淀政策未收录」。
            # 只改检索词，提示词仍用原问题（ADR-0066 口径）；证据层 E-15 保留作双保险。
            if agent.get("id") == "policy" and not _districts_in(search_query):
                # 「全市」哨兵（2026-12-18 评审修复，缺口 A）：问句/会话点名
                # 「全市」时不把档案区拼进检索词，否则检索范围被档案区收窄。
                _sess_dq = (sess_ctx or {}).get("district") or ""
                if not _is_district_all(search_query) and not _is_district_all(_sess_dq):
                    _dq = (_district_full(_sess_dq)
                           or _district_full((child or {}).get("district") or ""))
                    if _dq:
                        search_query = "%s %s" % (_dq, search_query)
            # ADR-0099：rag_query 只能在 policy 区名拼接之后派生。W-11 补词只进
            # 检索问句（桥接 payload / 挑文件 / 挑证），不回写 search_query；
            # 下游省/区过滤、时效校验、W-14、实体缺口、web_query 继续吃规范问句。
            rag_query = "%s%s" % (search_query, _rag_append if _rag_augment else "")
            if _rag_augment:
                trace.append({"code": "W-11", "text": "入口检索补词「%s」（短名单 gate=%s）" % (
                    _rag_append, _rag_gate or "-")})
                LOG.info("[%s] W-11 入口检索补词 | 入口=%s | gate=%s | 规范问句=%s | 检索问句=%s",
                         rid, entry_id, _rag_gate or "-", search_query[:60], rag_query[:60])
            evidence, ev_src, coverage, pool = rag_search(
                rag_query, cfg, rid, top_k=pool_top_k, per_doc_cap=per_doc_cap,
                agent=agent["id"], target_mode=question_mode(search_query, child))
            # ADR-0068：问某省时剔掉「标题属于别的省」的本地资料（如问河北却混进
            # 「1.1 北京的制度定性」）。放在 put_evidence 之前，缓存里也不留他省段。
            evidence, _prov_dropped = _filter_evidence_by_province(evidence, search_query, rid)
            # 升学政策入口（2026-12-18 E-15）：问某区时剔掉「标题/目录属于别的区」的
            # 本地资料（问东城却混进西城文件）；市级/国家/横向对照文件保留。
            # 触发来源优先级：本轮问题 > session_slots 回传 > 档案 district。
            evidence, _dist_dropped = _filter_evidence_by_district(
                evidence, search_query, (sess_ctx or {}).get("district"),
                child, agent["id"], rid)
            # ADR-0088 E-14：制度口径。语料 frontmatter 的「适用范围」在这里落地：
            # ① 3+1+2 下不存在的组合行（物理+历史并选）直接删掉，② 每条证据补 scope，
            # 供提示词标注「北京口径、外省仅参照」。不动数字口径（那是口径标注的事）。
            evidence, _scope_info = answer_gate.apply_scope(
                evidence, question or search_query, rid, child=child)   # ADR-0100 E-14：制度由题面/单省/档案判定
            put_evidence(qid, evidence, ev_src, coverage, pool)
            LOG.info("[%s] E-04 候选池 %d 段（单文档≤%d 段）", rid, len(pool), per_doc_cap)
            # 职业字典：确定性查询，不走向量。命中就把大典原文顶到 [1]，
            # 并把「无资料/降级」的覆盖状态抬成 full —— 手里握着权威定义时不允许答「没资料」。
            # 追问轮复用缓存，这里靠 chunk_id 去重，不会重复注入。
            ev_rag_n = len(evidence or [])
            occ_hits = []
            if (cfg.get("occupation") or {}).get("enabled", True):
                t_occ = time.time()
                try:
                    occ_hits = occupation.lookup(question)
                except Exception as exc:      # 字典坏了不能拖垮整条链路
                    LOG.warning("[%s] T-01 职业字典查询失败：%s", rid, str(exc)[:120])
                    occ_hits = []
                if occ_hits:
                    have = {e.get("chunk_id") for e in (evidence or [])}
                    occ_ev = [e for e in occupation.to_evidence(occ_hits) if e["chunk_id"] not in have]
                    # 问「要选什么科 / 对口什么专业」时，附带一条 职业→专业→选科 的映射证据
                    if occ_ev and occupation.wants_chain(question):
                        chain_ev, chain = occupation.chain_evidence(occ_hits[0]["rec"].get("code"))
                        if chain_ev:
                            occ_ev.append(chain_ev)
                            trace.append({"code": "T-02", "text": "专业映射命中：%s → %s（%s）" % (
                                chain["job"].get("name"), "、".join(chain["majors"]), chain.get("selection"))})
                        else:
                            LOG.info("[%s] T-02 专业映射未覆盖：%s（%s）", rid,
                                     occ_hits[0]["rec"].get("name"), (chain or {}).get("reason"))
                    # 相近职业候选集由代码给：模型只能在「同叫法备选 + 同小类兄弟」里挑，
                    # 避免它从 1636 条里随手抓一个不相关的（「程序员」曾挑了 4-04-04-01
                    # 网络管理员，而真正该并列的 2-02-10-03 一直在证据里没被用）。
                    if occ_ev:
                        rel = occupation.related_evidence(occ_hits[0]["rec"].get("code"))
                        if rel and rel["chunk_id"] not in ({e.get("chunk_id") for e in occ_ev} | have):
                            occ_ev.append(rel)
                    if occ_ev:
                        evidence = occ_ev + list(evidence or [])
                        for i, e in enumerate(evidence, 1):
                            e["id"] = i
                        coverage = dict(coverage or {})
                        coverage["occ_hit"] = True
                        if coverage.get("status") in (None, "", "none", "degraded", "partial"):
                            coverage["status"] = "full"
                        trace.append({"code": "T-01", "text": "职业字典命中 %d 条（%s）" % (
                            len(occ_ev), "；".join("%s %s" % (h["rec"].get("code"), h["rec"].get("name"))
                                                  for h in occ_hits))})
                        LOG.info("[%s] T-01 职业字典 | 命中=%d 条 | %.0fms | %s", rid, len(occ_ev),
                                 (time.time() - t_occ) * 1000, [h["rec"].get("name") for h in occ_hits])
            ev_label = {"rag": "本地 RAG", "rag-degraded": "检索服务异常（向量库不可用，本次按无资料作答）"}.get(
                ev_src, "模拟知识库")
            trace.append({"code": "E-04", "text": "检索命中 %d 段（%s）" % (ev_rag_n, ev_label)})
            LOG.info("[%s] E-04 检索 | 来源=%s | 命中=%d 段 | 覆盖=%s | 耗时=%.2fs",
                     rid, ev_src, len(evidence), coverage.get("status"), time.time() - t)
            ret = coverage.get("retrieval") or {}
            # scope：本次检索实际用了哪个语料范围。agent 命中 0 份时这里显示 -/0，
            # 与路由行对照就能定位「是路由错了还是语料没入库」。
            sc = ret.get("scope") or {}
            LOG.info("[%s] E-06 账本 | 范围=%s(%s 份) | 宽召回=%s 配额=%s 文件=%s | 限流删=%s 覆盖删=%s | 最终=%d | 池=%d",
                     rid, sc.get("agent") or "全量", sc.get("docs", "-"),
                     ret.get("raw", "-"), ret.get("quota", "-"), ret.get("files", "-"),
                     ret.get("dropped_cap", "-"), coverage.get("dropped_by_coverage", 0),
                     len(evidence), len(pool or []))
            # E-07 分类召回计数（R1）：桥接带 category 账本才记（不带 = 未开/非分类路径）
            if isinstance(ret.get("category"), dict) and ret["category"]:
                trace.append({"code": "E-07", "text": "分类召回：取样 %s（配额 %s）" % (
                    "、".join("%s%d" % (k, v) for k, v in ret["category"].items()),
                    "、".join("%s%d" % (k, v) for k, v in (ret.get("category_recall") or {}).items()))})
                LOG.info("[%s] E-07 分类召回 | 取样=%s | 配额=%s | 各类宽召回原始=%s", rid,
                         json.dumps(ret["category"], ensure_ascii=False),
                         json.dumps(ret.get("category_recall") or {}, ensure_ascii=False),
                         json.dumps(ret.get("category_raw") or {}, ensure_ascii=False))
            # E-11 文件级检索（F2 两段式，2026-11-23 拍板）：coverage.file_select 记
            # 两级信息——rule_n=规则短名单份数，llm_mode=model（LLM 精挑）/
            # fallback（LLM 失败→短名单兜底）/ off（纯规则）。桥接侧账本
            # coverage.retrieval.files 带 files 请求时是 {requested,matched,unknown}、
            # 不带时是 int——同键双态，E-06 账本行顺带可见。
            if coverage.get("file_select"):
                fp = coverage.get("file_select") or {}
                llm_mode = fp.get("llm_mode") or "off"
                if fp.get("mode") == "fallback":
                    # 归因要如实（spec 轴 review 2026-11-23）：两种回退原因不同——
                    # shortlist empty=规则没认出该题；empty result=规则选出了、桥接零命中
                    _why = ("规则未认出该题" if fp.get("reason") == "shortlist empty"
                            else "范围收敛零命中")
                    trace.append({"code": "E-11", "text": "文件短名单：%s，回退分类召回（%s）" % (
                        _why, fp.get("reason") or "-")})
                    LOG.info("[%s] E-11 文件级检索 | mode=fallback | %s | reason=%s",
                             rid, _why, fp.get("reason") or "-")
                else:
                    _mode_txt = (" → LLM 精挑" if llm_mode == "model"
                                 else "（LLM 失败已用全名单兜底）" if llm_mode == "fallback"
                                 else "（纯规则，核心页已含名单内）")
                    _core = "，核心页并入 %d" % fp["core_added"] if fp.get("core_added") else ""
                    trace.append({"code": "E-11", "text": "文件短名单 %d 份%s，下发 %d 份%s" % (
                        fp.get("rule_n") or 0, _mode_txt, fp.get("n") or 0, _core)})
                    LOG.info("[%s] E-11 文件级检索 | llm_mode=%s | 短名单=%s 份 | LLM选=%s | 核心页并入=%s | 下发=%d 份 | files=%s",
                             rid, llm_mode, fp.get("rule_n", "-"), fp.get("picked", "-"),
                             fp.get("core_added", "-"), fp.get("n") or 0,
                             "、".join(fp.get("files") or []))
            # E-08 挑证（R2）：mode=model 模型挑证 / mode=rule 规则序（回退或 B 组对照口径）
            if coverage.get("pick"):
                p = coverage.get("pick") or {}
                # 可答性（答案级联网触发，2026-11-25）：挑证模型对「候选能不能
                # 直接回答问题」的独立判断，与挑几段分开——E-08 账本里如实可见
                _ans = {"full": "可答", "partial": "部分可答", "no": "不可答"}.get(
                    p.get("answerable") or "")
                _ans_note = ("｜可答性=%s" % _ans + (
                    "（缺：%s）" % p.get("ans_missing")
                    if p.get("answerable") != "full" and p.get("ans_missing") else "")) if _ans else ""
                trace.append({"code": "E-08", "text": "证据挑选：%s模式挑 %d 段（%s）%s%s" % (
                    "模型" if p.get("mode") == "model" else "规则序",
                    p.get("n") or 0, p.get("reason") or "-",
                    "；类目兜底 %d 处" % len(p.get("category_fallback") or []) if p.get("category_fallback") else "",
                    _ans_note)})
                LOG.info("[%s] E-08 挑证 | mode=%s | 挑=%d 段 | spread=%s | 分数补足=%d | 兜底1=%d 处 | 可答性=%s | 缺=%s",
                         rid, p.get("mode"), p.get("n") or 0,
                         json.dumps(p.get("spread") or {}, ensure_ascii=False),
                         p.get("backfill") or 0, len(p.get("category_fallback") or []),
                         p.get("answerable") or "-", p.get("ans_missing") or "-")
            # T-03 类型补位（chunk-types 计划 M3）：只有 rag 侧真触发了才有这个键；
            # 「池中无可补段」也算触发——补不到也要留账，便于复盘是没标签还是没候选。
            if coverage.get("type_backfill"):
                trace.append({"code": "T-03", "text": "类型补位：%s" % coverage["type_backfill"]})
            # E-09 核心页补位命中（R4 兜底 2）：core_boost 补位单独记账，不混入自然召回
            if ret.get("core_added"):
                core_hits = sum(1 for e in (evidence or [])
                                if str(e.get("file_name") or "") in set(ret["core_added"]))
                trace.append({"code": "E-09", "text": "核心页补位命中 %d/%d 段（单独记账）" % (
                    core_hits, len(ret["core_added"]))})
                LOG.info("[%s] E-09 核心页补位 | 补位文件=%s | 命中最终=%d 段", rid,
                         "、".join(ret["core_added"]), core_hits)
            # E-10 资料线索（R3 摘要区）：挑证路径且开关开才带（digest_k=0/非挑证路径
            # 不带该键，行为与现状一致）；线索进【资料线索】区块，不参与引用编号
            if coverage.get("digest"):
                trace.append({"code": "E-10", "text": "资料线索 %d 条进摘要区（库内相关但未展开，不参与引用编号）"
                                                      % len(coverage["digest"])})
                LOG.info("[%s] E-10 资料线索 | 摘要区 %d 条（进【资料线索】区块，不参与引用编号）",
                         rid, len(coverage["digest"]))
            if coverage.get("status") == "none" and pool:
                LOG.info("[%s] E-06 候选池 %d 段仍在（未删除），可按 chunk_id 回捞", rid, len(pool))
            cov_note = {
                "none": "资料与本题不匹配，按无资料作答（缺失：%s）" % "、".join(
                    m.get("value") or "" for m in (coverage.get("missing") or [])) ,
                "partial": "资料只部分覆盖（缺失：%s）" % "、".join(
                    m.get("value") or "" for m in (coverage.get("missing") or [])),
                "full": "资料覆盖问题要素",
                "skipped": "未做覆盖判定",
                "degraded": "向量检索服务异常（分数全 -1），不使用字面匹配段，按无资料作答",
            }.get(coverage.get("status"), "")
            if coverage.get("status") in ("none", "partial", "degraded"):
                trace.append({"code": "E-05", "text": "证据覆盖：%s" % cov_note})
                LOG.info("[%s] E-05 覆盖 | %s | 可用范围=%s", rid, cov_note,
                         "、".join(coverage.get("usable_scope") or []) or "-")
            for e in evidence:
                LOG.info("[%s]   #%d %s | 年份=%s | %d字 | 分数=%s | %s | %s",
                         rid, e.get("id"), qclog.brief(e.get("title"), 40),
                         e.get("year") or "未标注", len(e.get("content") or ""),
                         ("%.4f" % e["score"]) if e.get("score") is not None else "-",
                         qclog.brief(e.get("source"), 30) or "-",
                         qclog.brief(e.get("content"), 50))

            # 降级到内置示例资料时不喂判定模型：假资料会诱导它编造分档与年份。
            brief_cfg = (cfg.get("intent") or {}).get("evidence_for_ask") or {}
            evidence_for_ask = evidence if (ev_src == "rag" and brief_cfg.get("enabled", True)) else []
            LOG.info("[%s] P-06 资料驱动 | %s", rid,
                     ("注入 %d 段真实检索资料" % len(evidence_for_ask)) if evidence_for_ask
                     else "开关关闭 / 检索降级 / 无资料，追问按原提示词收手")

            # ADR-0071：时效校验也吃还原后的词。此前 disclaimer_for 用 search_query、
            # 这里用 question 原句，两处口径不一致——「广东呢，采用什么模式」被判
            # 非政策题，时效校验整条跳过（V-03 skip）。
            gate = validity_gate(search_query, evidence)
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

            # W-01 联网检索兜底（lan-share 票07，2026-11-23 拍板）：只在两种
            # 机器可判定的缺口触发——本地未覆盖（E-05 none）或年份超出（V-03
            # blocked）。结果并入证据列表继续编号、带网络来源标注、官方域名
            # 优先；失败/空按原「无资料」路径走（W-02），绝不阻塞主链路。
            # 不给模型「觉得资料不准就联网」的自由裁量——本地人工口径的
            # 权威性优先（Q10 档位漂移的教训：网页数字没经过人工校准）。
            web_trig = None
            web_query = search_query
            _web_gap_note = ""
            # 「本地未覆盖」的机器可判信号（票07 + 2026-11-25 答案级扩展）：
            # ①E-05 none：短名单空回落全量检索后的覆盖判定 / 非 files 路径挑空；
            # ②文件挑选 LLM 明确挑 0 份（llm_mode=fallback 且 reason 以
            #   「挑选 0 份」开头）——LLM 看过短名单后断定无一相关，是两段式
            #   世界里诚实的「没覆盖」（2026-11-23 实测：空调加氟/注册资本类
            #   外星题即此归因）。「挑选 1-2 份不足」=KB 部分相关（Q5 分龄表），
            #   基础设施失败（模型未配置/非 JSON）不是覆盖信号——均不触发；
            # ③答案级（2026-11-25 拍板：颗粒度从文件级升到答案级）：文件挑选
            #   挑到文件只说明话题沾边，不代表文件里有答案（问「××是什么」、
            #   资料只有条文）。挑证模型看过全部候选段后断定没有任何内容能
            #   支撑答案（answerable=no）→ 触发。只有模式挑证的判断才算数
            #   （规则序没有这个判断）；子开关 web_search.on_answer_no 控制，
            #   关闭时回到两信号旧行为（回归底线）。files 模式挑空被按分数
            #   强制补足的（Q5 过严）也如实带上 no——弹药是兜底给的，联网补的
            #   才是真答案。
            fp = coverage.get("file_select") or {}
            llm_zero = (fp.get("llm_mode") == "fallback"
                        and str(fp.get("reason") or "").startswith("挑选 0 份"))
            pk = coverage.get("pick") or {}
            _pgap_ctx = _partial_official_gap(pk, question or search_query)
            ans_no = (pk.get("mode") == "model" and pk.get("answerable") == "no")
            # W-08 标记：挑证不可信/没料 + 非政策题 → 证据降为仅背景（ADR-0073
            # 遗留收口，2026-12-10）；answer_note 拼装段消费
            ev_bg_note = False
            # ③.5 挑证不可信（2026-12-09）：挑证模型失败/未配置 → 回退规则序，
            # 此时没有 answerable，无法判断「本地够不够」。规则序只能保证话题沾边，
            # 常是「资料全在但正文一句都没引用」。用户口径：这种要开放联网检索。
            # 开关 web_search.on_pick_rule（缺省开）；关掉即回到旧行为。
            if pk.get("mode") == "model":
                ans_missing = not pk.get("answerable")
            else:
                # mode=rule 是实验对照开关（reason 为空），不算「不可信」不联网；
                # 只有回退口径（reason 写明「规则序回退（…）」）才补。
                ans_missing = bool(str(pk.get("reason") or ""))
            if coverage.get("status") == "none" or llm_zero:
                web_trig = "kb-none"
            elif ans_no and (cfg.get("web_search") or {}).get("on_answer_no"):
                web_trig = "answer-no"
            elif ans_missing and (cfg.get("web_search") or {}).get("on_pick_rule", True):
                # 挑证不可信要不要补网，按「本题需不需要官方知识」判（_policy_need：
                # 政策字眼/院校/省份）。教养类补上也只会搜回「少年班神童」这类泛新闻，
                # 交模型通识更诚实。闸门只看原问题，不看下面拼的背景。
                if not _policy_need(search_query, evidence, cfg):
                    trace.append({"code": "W-08",
                                  "text": "挑证不可信，但本题不需要官方知识/政策，交模型通识（未联网）"})
                    LOG.info("[%s] W-08 挑证不可信但不联网 | 非政策题 | 问题=%s",
                             rid, str(search_query or "")[:40])
                    # ADR-0073 遗留收口（2026-12-10）：仅不联网不够——本地偏题证据
                    # 照进提示词的话，模型还是拿政策文件答教养题（2.4 四题实测：
                    # 「纠结怎么办」答成「先锁专业门槛」）。标记后 answer_note 追加
                    # 「证据降为仅背景」，走真通识。
                    ev_bg_note = True
                else:
                    # 带学段背景去搜（2026-12-09 用户口径）：问题常是半截话
                    # （「固定班和走班有什么区别」），裸搜落进学前班/民族预科班；
                    # 拼上「高中选科」后落到「选课走班」「新高考改革」。学段取
                    # dp_tgt 的 span（问题明说优先、档案兜底），高中拼「高中选科」，
                    # 初中/小学/幼儿园拼学段词。
                    _span = str((dp_tgt or {}).get("span") or dp_span or "")
                    _bg = "高中选科" if _span in ("", "高中") else _span
                    web_trig = "pick-rule"
                    if _bg not in search_query:
                        web_query = "%s，%s" % (_bg, search_query)
                    LOG.info("[%s] W-01 联网背景=%s | 学段=%s | 查询=%s",
                             rid, _bg, _span or "-", str(web_query or "")[:60])
            elif ((cfg.get("web_search") or {}).get("on_answer_partial", True)
                  and _pgap_ctx):
                # W-14 官方硬事实缺口（ADR-0098，2026-12-22）：挑证判 partial 且缺项是
                # 官方硬事实（时间节点/规定/报名/补报/截止/锁科）→ 定向官方域补一轮。
                # 「什么时候定选科最合适」「中途还能调整选科吗」的缺项就是这个，旧触发链
                # 只认 answerable=no/缺失（ans_missing），partial 是 truthy 永远够不着。
                # 只认缺项文本，不叠 _policy_need（评审实测 ③④ 的 _policy_need 恒 False）；
                # 策略类 partial 的缺项不含强标记，不误触发。开关关闭回旧行为。
                web_trig = "answer-partial"
                _pgap = _pgap_ctx
                trace.append({"code": "W-14",
                              "text": "挑证判部分可答，缺项涉官方硬事实 → 联网补官方来源（缺：%s）"
                                      % _pgap[:60]})
                LOG.info("[%s] W-14 官方硬事实缺口联网（partial）| 缺=%s",
                         rid, str(_pgap or "")[:60])
            elif gate.get("status") == "blocked":
                web_trig = "stale"
            # ⑤省份缺口（ADR-0061）：问题点名了省份、但证据里没有该省的本地
            #   政策文件（标题归属判定，见 _province_gap）——语料以北京为主，
            #   外省政策题本地必然空手。查询用 search_query（ADR-0066：原问题在追问轮是
            #   「广东呢」，零主题，联网只能搜到「广东全民终身学习平台」这类泛首页）
            #   official_first 强制打开（用户口径：一定要官方网站，搜不到官方
            #   就不挂链接，W-02 兜底明说）。不挂他省链接由 append_official_links
            #   的省份过滤负责，两层各管各的。2026-12-09 ADR-0076：实体缺口已移到
            #   本段之后（独立 if），省份缺口优先——同时命中时先补该省官方文件。
            if not web_trig and (cfg.get("web_search") or {}).get("on_province_gap"):
                pmiss = _province_gap(search_query, evidence)
                if pmiss:
                    # ADR-0069：够不够用**由挑证模型判**，不再用「本地段数 ≥6」这种
                    # 数段数的代码规则。用户口径：这种判断要用 LLM。
                    # 挑证模型已经在看全部候选，我们让它顺手判 province_ok——
                    # 「这些资料讲的是不是家长问的那个省的规则」。问广东、候选全是
                    # 北京制度文件（出处还挂着北京市招生规定）时它会判 false。
                    _pk = coverage.get("pick") or {}
                    _prov_ok = _pk.get("province_ok")
                    _prov_ans = str(_pk.get("answerable") or "") or "-"
                    _prov_note = _pk.get("province_note") or ""
                    # ADR-0071：只看 province_ok 会让「全国通用资料」判成本地够用
                    # （缺本省专条反而不联网）。联合 answerable：partial/no 一律补官方源。
                    if not province_gap_needs_web(_pk, cfg):
                        LOG.info("[%s] W-06 本地资料够用（省籍=是，可答=full），不联网 | 省=%s | %s",
                                 rid, "、".join(pmiss), _prov_note or "-")
                        trace.append({"code": "W-06",
                                      "text": "模型判定本地资料可用，未联网补充（本地无%s官方文件）"
                                              % "、".join(pmiss)})
                    else:
                        web_trig = "province-gap"
                        web_query = search_query
                        LOG.info("[%s] W-01 省份缺口联网 | 省=%s | 省籍判定=%s | 可答性=%s | %s",
                                 rid, "、".join(pmiss),
                                 "是" if _prov_ok is True else ("否" if _prov_ok is False else "无信号"),
                                 _prov_ans, _prov_note or "-")
            # ④实体缺口（2026-11-25；2026-12-09 ADR-0076 移到省份缺口之后）：
            #   问题点名了某校/某专业，本次证据里没有该名称——定向搜官方域补证。
            #   查询=实体名+选考科目要求，省名只取问题点名的省（entity_gap_query），
            #   问题没点名时官方域由档案省兜底（ADR-0075）。搜不到按 W-02 明说。
            if not web_trig and (cfg.get("web_search") or {}).get("on_entity_gap"):
                miss = _entity_gap(search_query, evidence)
                if miss:
                    web_trig = "entity-gap"
                    web_query = entity_gap_query(search_query, miss)
                    LOG.info("[%s] W-01 实体缺口联网 | 实体=%s | 查询=%s",
                             rid, "、".join(miss[:3]), str(web_query)[:60])
            # 注：ADR-0063 的「追问补主语」段已退役——还原统一在上面的 resolve_context
            # 做（search_query 已是完整问句），这里再拼一次会把主语拼重复。
            # 用户口径（2026-12-09）：联网只服务于「需要官方知识/政策」的问题。
            # 教养/习惯类即使本地没料也不补网——官方域没有答案，补上只有噪声，
            # 这类直接交模型通识（提示词本就允许通识作答，且不得假装有据）。
            # pick-rule 在上面的分支里已自带同一判据；entity-gap / province-gap
            # 天然是政策/官方知识，不在此列。开关 web_search.policy_only 可关回去。
            if (web_trig in ("kb-none", "answer-no", "stale")
                    and (cfg.get("web_search") or {}).get("policy_only", True)
                    and not _policy_need(search_query, evidence, cfg)):
                trace.append({"code": "W-08",
                              "text": "本题不需要官方知识/政策，交模型通识（未联网）"})
                LOG.info("[%s] W-08 非政策题不联网 | 触发=%s | 问题=%s",
                         rid, web_trig, str(search_query or "")[:40])
                web_trig = ""
                ev_bg_note = True   # 同上：证据降为仅背景，交真通识（ADR-0073 遗留收口）
            # ADR-0075：档案省份归一，供联网官方域限定与挂链兜底使用。
            _pprov = _profile_province_list(child)
            if agent.get("id") == "policy" and not child_explicit_province(search_query):
                # 升学政策入口=北京库（2026-12-18）：问题只点区名（「东城区幼升小」）不点省名时，
                # 官方域按「点名北京」定向；家长明说他省（「上海幼升小」）以点名为准。
                _pprov = ["北京"]
            if web_trig and websearch.enabled(cfg):
                _wcfg = cfg
                if web_trig in ("province-gap", "answer-partial") or agent.get("id") == "policy":
                    # ADR-0061 用户口径：省份缺口一定要官方网站。official_first
                    # 先限定官方域搜一轮（6 秒超时），空手再放开全网——搜到的
                    # 非官方条目照常进池但不会挂链接（tier 门在 1084 行）。
                    # 升学政策入口一律 official_first（2026-12-18 Q11）：政策题只认官方来源。
                    _wcfg = dict(cfg)
                    _wcfg["web_search"] = dict(cfg.get("web_search") or {})
                    _wcfg["web_search"]["official_first"] = True
                web_res = websearch.search(web_query, _wcfg, rid, _pprov)
                if web_res:
                    base = len(evidence or [])
                    # 三档来源（2026-11-24）：官方 / 已知非官方平台 / 未标注。
                    # 只影响标注与提示词口径，不改变证据本身的编号与引用方式。
                    cred = {"official": "网络来源（官方）",
                            "unofficial": "网络来源（非官方平台）",
                            "unknown": "网络来源（公开资料）"}
                    for i, r in enumerate(web_res, 1):
                        tier = r.get("tier") or ("official" if r.get("official") else "unknown")
                        _ev = {
                            "id": base + i,
                            "title": r["title"],
                            "content": r["content"],
                            "source": "web:%s" % r["domain"],
                            "org": r["domain"],
                            "credibility": cred.get(tier, cred["unknown"]),
                            "tier": tier,
                            "year": "",
                            "score": None,
                            "web": True,
                        }
                        # ADR-0058：只有官方域才挂 links。links 是「官方原文」与正文
                        # 编号的触发条件（见 append_official_links / 统一要求 5）——
                        # 学习计划、经验贴、文库资料不是政策，不该带可点链接与角标。
                        if tier == "official":
                            # ADR-0061：不传 no（域名）——挂链 label 取 title（文件标题），
                            # 家长看到「“3+1+2”模式 多省区发布…」比看到 dxs.moe.gov.cn 友好。
                            _ev["links"] = [{"url": r["url"], "title": r["title"]}]
                        evidence.append(_ev)
                    coverage = dict(coverage or {})
                    coverage["web"] = {
                        "trigger": web_trig, "n": len(web_res),
                        "official": sum(1 for r in web_res if r.get("tier") == "official"),
                        "unofficial": sum(1 for r in web_res
                                          if r.get("tier") == "unofficial"),
                        "unknown": sum(1 for r in web_res
                                       if (r.get("tier") or "unknown") == "unknown"),
                    }
                    # llm_zero 路径进来时状态还是 skipped（files 模式），一并迁到 web
                    if coverage.get("status") in ("none", "skipped"):
                        coverage["status"] = "web"
                    trace.append({"code": "W-01", "text": "联网检索补充 %d 条（官方 %d / 非官方 %d）｜触发=%s" % (
                        len(web_res), coverage["web"]["official"],
                        coverage["web"]["unofficial"], web_trig)})
                    # ADR-0099：W-14 补搜回来是否真命中缺项（三态，宁漏勿误）。
                    # 只有明确 False 才记 W-15 + 软口径；不删证据、不改 E-08、不拒答。
                    if web_trig == "answer-partial":
                        _wgf = _web_gap_filled(_pgap_ctx, web_res)
                        if _wgf is False:
                            _web_gap_note = (
                                "【缺口声明·必须写进正文】目前可核实的公开资料暂缺对应官方原文，"
                                "未找到能直接支撑该缺项的官方材料；以下相关部分依据通用培训资料（非官方）"
                                "与公开信息，仅供参考，具体以当年官方通知为准。"
                                "不得把非官方或往届口径写成官方规定。"
                            )
                            trace.append({"code": "W-15",
                                          "text": "官方缺口经官方层校验未覆盖（缺：%s）→ 必写缺口声明"
                                                  % _pgap_ctx[:60]})
                            LOG.info("[%s] W-15 官方缺口官方层未覆盖 | 缺=%s | 联网=%d 条（官方 %d）",
                                     rid, _pgap_ctx[:60], len(web_res),
                                     sum(1 for _it in web_res if _it.get("tier") == "official"))
                    # 证据缓存要带上 web 段：追问轮复用同一 qid 的证据列表
                    put_evidence(qid, evidence, ev_src, coverage, pool)
                else:
                    trace.append({"code": "W-02", "text": "联网检索失败/空手，按原路径作答（触发=%s）" % web_trig})
                    LOG.warning("[%s] W-02 联网检索空手（触发=%s），保持覆盖=%s", rid, web_trig,
                                 coverage.get("status"))
                    # ADR-0100：官方层为空也是“未覆盖”，partial 必记 W-15 并强制缺口声明。
                    if (web_trig == "answer-partial"
                            and _web_gap_filled(_pgap_ctx, []) is False):
                        _web_gap_note = (
                            "【缺口声明·必须写进正文】目前可核实的公开资料暂缺对应官方原文，"
                            "未找到能直接支撑该缺项的官方材料；以下相关部分依据通用培训资料（非官方）"
                            "与公开信息，仅供参考，具体以当年官方通知为准。"
                            "不得把非官方或往届口径写成官方规定。"
                        )
                        trace.append({"code": "W-15",
                                      "text": "官方缺口联网无官方结果（缺：%s）→ 必写缺口声明" % _pgap_ctx[:60]})
                        LOG.info("[%s] W-15 官方缺口无官方结果 | 缺=%s", rid, _pgap_ctx[:60])

            # ── 定向检索（ADR-0053 详细规划链 / ADR-0056 直答预检）─────────
            # 详细规划轮：两轮查询全量（执行层 + 教材层）。
            # 直答轮：只发规划层一轮、条数少（用户拍板「直答也做一轮轻量检索」）——
            # 首答也要有具体内容，否则家长不点「给出更详细的计划」就只拿到通用框架。
            # 目标年级取 plan_target：问题写了学段（含家长明说「现在三年级」）就用问题的，
            # 没写就用档案年级。official_first 关掉：实测官方域对这类内容四条全不相干
            # （教研总结/教案/大学课程大纲）。学段污染由 filter_by_span 硬卡（W-03），
            # 年级定向由 prefer_target_grade 排序（DP-05，只排序不丢）。
            # W-01 的 answerable=no 自动兜底在上面已跑完，两段互不干扰。
            # 直答预检（ADR-0056）：learning + 规划类词 + 非详细版轮 → 首答也检一轮。
            # flow 要到判型之后才定，这里按同一份配置先判「该不该预检」；真到问诊流
            # 也不会白检——问诊分支在判型后就 return，检索块只在标准流执行。
            # 已由 W-01 联网兜底的轮不再预检（那一轮证据已是网络内容，重复检同一批）。
            _direct_search_on = bool(
                dp_cfg.get("direct_search", True) and not dp_on
                and agent.get("id") == "learning"
                and (dp_tgt or {}).get("span")
                and any(k in question for k in (dp_cfg.get("keywords") or []))
                and str((coverage or {}).get("status") or "") != "web")
            if dp_on or _direct_search_on:
                if (dp_tgt or {}).get("span"):
                    _t0 = time.time()
                    _wc = dict(cfg)
                    _wc["web_search"] = dict(cfg.get("web_search") or {})
                    _wc["web_search"]["official_first"] = bool(dp_cfg.get("web_official_first", False))
                    # ADR-0055 D11：先拆 PlanBrief，再发分级查询；直答轮只发规划层一条。
                    _dp_brief = plan_brief.build_brief(question, child, dp_tgt)
                    _dp_cur = curriculum_map.for_brief(_dp_brief)
                    _qrows = plan_queries.build_plan_queries(_dp_brief, _dp_cur)
                    if not dp_on:
                        _qrows = [q for q in _qrows if q.get("kind") == "plan"][:1] or _qrows[:1]
                    if not _qrows:
                        # 地图/拆题都没命中时保留 0053 的两条兜底，不空手
                        _fallback = websearch.deep_plan_queries(dp_tgt, question)
                        _qrows = [{"query": q, "kind": ("plan" if i == 0 else "textbook"),
                                   "label": ("安排" if i == 0 else "教材")}
                                  for i, q in enumerate(_fallback)]
                    if dp_on:
                        _per_q = max(1, int(dp_cfg.get("web_per_query") or 4))
                    else:
                        _per_q = max(1, int(dp_cfg.get("direct_per_query") or 3))
                    _wc["web_search"]["max_results"] = _per_q
                    _wr, _seen, _hits = [], set(), []
                    # 已进证据池的联网条目（W-01 自动兜底刚检过同一批）不重复并入
                    for _e in (evidence or []):
                        for _l in (_e.get("links") or []):
                            if isinstance(_l, dict) and _l.get("url"):
                                _seen.add(str(_l["url"]))
                    for _qi in _qrows:
                        _wq = str(_qi.get("query") or "")
                        _qkind = str(_qi.get("kind") or "plan")
                        _part = websearch.filter_by_span(
                            websearch.search(_wq, _wc, rid, _pprov), dp_tgt["span"], rid)
                        _got = 0
                        for _it in _part:
                            _key = str(_it.get("url") or "")
                            if _key and _key in _seen:
                                continue
                            if _key:
                                _seen.add(_key)
                            _it["_query"] = _wq
                            _it["_qkind"] = _qkind
                            _wr.append(_it)
                            _got += 1
                        _hits.append("%s→%s→%d" % (_qkind, qclog.brief(_wq, 14), _got))
                    trace.append({"code": "DP-09",
                                  "text": "分级检索 %d 条：%s" % (
                                      len(_qrows), " / ".join(
                                          "%s:%s" % (q.get("kind"), qclog.brief(q.get("query"), 14))
                                          for q in _qrows))})
                    _wr = websearch.prefer_target_grade(_wr, dp_tgt.get("grades") or [], rid)
                    _merge_cap = dp_cfg.get("web_max_results") if dp_on else dp_cfg.get("direct_max_results")
                    if _merge_cap:
                        _wr = _wr[:max(1, int(_merge_cap))]
                    if _wr:
                        _cred = {"official": "网络来源（官方）",
                                 "unofficial": "网络来源（非官方平台）",
                                 "unknown": "网络来源（公开资料）"}
                        _gname = "、".join(dp_tgt.get("grades") or []) or dp_tgt["span"]
                        base = len(evidence or [])
                        for i, r in enumerate(_wr, 1):
                            _tier = r.get("tier") or ("official" if r.get("official") else "unknown")
                            # D11 的五类证据各司其职：安排/教材/知识点/解法/衔接。
                            # 落进证据标题，模型据此分工，也是 DP-02 可归因字段。
                            _kind = {"plan": "安排", "textbook": "教材", "knowledge": "知识点",
                                     "solution": "解法", "bridge": "衔接"}.get(
                                         str(r.get("_qkind") or ""), "教材")
                            _ev = {
                                "id": base + i, "title": r["title"], "content": r["content"],
                                "source": "web:%s" % r["domain"], "org": r["domain"],
                                "credibility": _cred.get(_tier, _cred["unknown"]),
                                "tier": _tier, "year": "", "score": None, "web": True,
                                "web_kind": _kind,
                            }
                            # ADR-0058：定向检索的学习计划/教材目录不是政策，
                            # 只有官方域才挂 links（= 允许正文编号与末尾原文清单）。
                            if _tier == "official":
                                _ev["links"] = [{"url": r["url"], "no": r["domain"],
                                                 "title": r["title"]}]
                            evidence.append(_ev)
                        coverage = dict(coverage or {})
                        coverage["web"] = dict(coverage.get("web") or {})
                        coverage["web"]["deep_plan"] = len(_wr)
                        trace.append({"code": "DP-02",
                                      "text": "%s补充 %d 条（目标=%s %s，来源=%s）" % (
                                          "定向检索" if dp_on else "直答预检",
                                          len(_wr), dp_tgt["span"], _gname,
                                          "问题" if dp_tgt.get("src") == "question" else "档案")})
                        LOG.info("[%s] DP-02 %s | %s | 合并=%d 条 | %.1fs",
                                 rid, "定向检索" if dp_on else "直答预检",
                                 " / ".join(_hits), len(_wr), time.time() - _t0)
                        put_evidence(qid, evidence, ev_src, coverage, pool)
                    else:
                        trace.append({"code": "DP-03", "text": "定向检索空手，仅按本地资料作答"})
                        LOG.warning("[%s] DP-03 定向检索空手 | %s", rid, " / ".join(_hits))
                else:
                    trace.append({"code": "DP-04", "text": "未识别到目标学段，仅按本地资料作答"})
                    LOG.info("[%s] DP-04 未识别到目标学段", rid)

            # ADR-0066：政策分级也吃还原后的词。「广东呢」原文里没有 POLICY_WORDS
            # → GENERAL（政策标号与原文清单的要求就全套不上，实测追问轮零链接）；
            # 还原成「广东采用什么高考选科模式」才判 POLICY。政策题的性质由语义决定，
            # 不由家长这句话说得够不够全决定。
            kind = disclaimer_for(search_query, agent)
            trace.append({"code": "D-05", "text": "免责分级：%s" % {"MEDICAL": "健康类（转介 + 观察阈值）", "POLICY": "政策类（来源 + 启用年份）", "GENERAL": "一般建议"}[kind]})
            LOG.info("[%s] D-05 免责分级=%s", rid, kind)

            # 本会话年级口径（ADR-0046）：家长在冲突里确认过一次就一路沿用，不再每轮重问；
            # 只有出现与它也不一致的新年级才再问一次。话题回到档案里这个孩子的年级时，
            # 静默撤销本会话口径，后续回到档案。
            sess_grade = session_grade(sess_ctx, child)
            _named = clean_conflict_value(explicit_grade(question, child) or "")
            kid_grade = str(child.get("grade") or "").strip()
            grade_reset = False
            if sess_grade and _named and kid_grade and norm_grade(_named) == norm_grade(kid_grade):
                sess_grade = ""
                grade_reset = True
                # 口径撤销必须把会话里的值也清掉：通用回灌会把 sess_ctx.grade 重新灌回槽位，
                # 只清局部变量等于没撤回
                sess_ctx.pop("grade", None)
                sess_ctx.pop("_conflict", None)
                trace.append({"code": "S-07", "text": "年级口径撤回：这轮提到档案里的年级「%s」，本会话临时口径作废，后续按档案" % _named})

            t = time.time()
            slots, missing, slot_trace, ctx = judge_slots(agent, question, child, cfg, decided=sess_grade)
            trace.extend(slot_trace)
            # 家长明确说了自家孩子现在的年级、与档案不同（judge_slots 挂起 _grade_hold）：
            # ADR-0056 用户拍板「按家长这次说的年级答」——不再等裁决，直接把口径定成家长
            # 说的那个，并把档案年级从上下文剔掉。否则模型同时看到「档案高二」和
            # 「问题里的三年级」，又会退回通用范式（2026-12-07 实测两轮）。
            _hold = str((ctx or {}).get("_grade_hold") or "").strip()
            if _hold and not grade_reset:
                slots["grade"] = _hold + "（家长本次说明）"
                ctx["grade"] = _hold
                ctx["_conflict"] = "grade"
                ctx.pop("_grade_hold", None)
                # decided 同步成本轮口径：detect_updates 拿它比旧口径，相同就不报
                # 「档案 vs 本次」冲突——用户拍板按家长说的答，就不再问「按哪个算」。
                sess_grade = _hold
                trace.append({"code": "S-07",
                              "text": "家长明确说了年级 %s（档案 %s）→ 本题按 %s 作答与检索，档案年级不进上下文" % (
                                  _hold, child.get("grade") or "未填", _hold)})
            if grade_reset:
                # 必须回写给前端：app.js 用 Object.assign 合并 session_context，只删不写的话
                # 旧口径会一直留在这条会话里，等于没撤回
                ctx["grade"] = kid_grade
                ctx["_conflict"] = "profile"
            elif sess_grade and not str((ctx or {}).get("grade") or "").strip():
                # 沿用口径的轮次：把口径放进 ctx，answer_note / mask 才读得到
                ctx["grade"] = sess_grade
            # 表单流的 _conflict 原本只活一轮（问诊流在 consult 分支单独接回）。
            # 年级口径要跨轮存活，其他裁决模式的 mask 同理，否则下一轮又把档案用上了。
            _stored_mode = (sess_ctx or {}).get("_conflict")
            if _stored_mode in ("mine", "unsure", "grade") and not (ctx or {}).get("_conflict"):
                ctx["_conflict"] = _stored_mode
            # 本会话前面几轮说过的信息：只作上下文，不回写档案。
            # 它比档案新——同一会话里家长刚说过的话，要压过档案里的旧值。
            for k, v in sess_ctx.items():
                # _ 开头是问诊内部状态（决策树），不是家长说过的信息，不进槽位
                if not (k and v) or k.startswith("_"):
                    continue
                # 年级只认「原话明确提出」（ADR-0042）：本会话里顺带提过的年级
                # （「三四年级」「初二数学怎么提」）不是孩子的年级，不能压过档案。
                # 本会话已有裁决口径时也跳过：年级由 judge_slots 按口径注入（ADR-0046），
                # 旧值盖上去会把刚定下的口径冲掉；本轮出现新冲突时同样等家长裁决。
                if k == "grade" and (grade_reset or sess_grade or (_named and kid_grade and norm_grade(_named) != norm_grade(kid_grade))):
                    continue
                if k == "grade" and not explicit_grade(question, child):
                    LOG.info("[%s] S-02 年级判定：会话里的「%s」不是原话明确提出，按档案作答", rid, v)
                    continue
                slots[k] = "%s（本会话已知）" % v
                ctx[k] = v
            # 已有本会话年级口径时，拿口径当基准比较（口径定成小学，再问「初中呢」要再问一次）
            _detect_base = dict(child or {})
            if sess_grade:
                _detect_base["grade"] = sess_grade
            for u in detect_updates(question, _detect_base):
                if ("冲突：" + u["key"]) in answered:
                    continue  # 这一轮已经裁决过，不再重复报告
                # 只报告，不写档：档案只能家长在档案页改
                trace.append({"code": "S-04", "text": "档案冲突：%s 现按「%s」，本次说「%s」→ 已列入追问，档案不改" % (
                    u["label"], u["old"] or "未填", u["value"])})
                LOG.info("[%s] S-04 档案冲突 %s：%s vs %s（不写入）", rid, u["key"],
                         u["old"] or "空", u["value"])
            # ADR-0076：区县槽位只在问题提到区县/城市时才取档案（slots.py:118），
            # 档案有区县而问题没提时会记「缺失 district」——这里标注真实口径，
            # 避免把「问题没提」误读成「档案缺区县」。
            _miss_txt = ",".join(s["key"] for s in missing) or "-"
            _kid_district = str((child or {}).get("district") or "").strip()
            if _kid_district and any(s["key"] == "district" for s in missing):
                _miss_txt = _miss_txt.replace(
                    "district", "district（问题未提区县，档案：%s）" % _kid_district)
            LOG.info("[%s] S-02 槽位 | 取得 %d 项：%s | 缺失 %d 项：%s | %.2fs",
                     rid, len(slots), json.dumps(slots, ensure_ascii=False) if slots else "-",
                     len(missing), _miss_txt, time.time() - t)

            # ── 类型判定前置（ADR-0045）────────────────────────────────────
            # 每题先判型（问诊官题不再跳过），再按题型分流问诊：L5/L2 才进剧本问诊、
            # L1/L3/L4 走标准流直答；判型不可信（失败/词根兜底）也走直答（F-04）。
            # 追问轮（ask_round>0）的形态锚定在 resolve_flow 里判，不在这里拦。
            t_par = time.time()
            got_out = {}

            def _detect(*args, **kwargs):
                # 旧并行版在 future.result() 上兜异常；改串行后要在这里接住，
                # 否则一次判定异常会把整次 prepare 打成 500。
                # 2026-11-28 上移到 consult 分支之前（P2）：问诊流首轮也要判类型，
                # 原位置在 consult return 之后，分支内调用会 NameError。
                try:
                    return detect_intent(*args, **kwargs)
                except Exception as exc:
                    LOG.warning("[%s] T-00 判定异常：%s", rid, exc)
                    return None, "判定异常（%s）" % type(exc).__name__

            ack, tree = "", []
            if restricted:
                # 收紧模式：类型照判，但不规划追问——省掉一次 8—17s 的调用。
                intent, intent_why = _detect(question, cfg, child, agent, want_ask=False)
                llm_ask = []
            elif force_answer or ask_round >= max_rounds:
                # 重试回答 / 已到轮次上限：只取类型、不再规划新一轮
                intent, intent_why = _detect(question, cfg, child, agent, want_ask=False)
                llm_ask = []
            elif ask_round <= 0:
                intent, intent_why = _detect(question, cfg, child, agent,
                                                  evidence=evidence_for_ask, got_out=got_out)
                llm_ask = got_out.get("ask") or []
                ack = got_out.get("ack") or ""
                tree = got_out.get("tree") or []
            else:
                intent, intent_why = _detect(question, cfg, child, agent)
                llm_ask, ack, tree = ask_next(question, cfg, child, agent, ctx={
                    "round": ask_round + 1,
                    "asked": sorted(answered),
                    "known": sess_ctx,
                    "answer": extra,
                    "tree": sess_ctx.get("_tree") or [],
                }, evidence=evidence_for_ask)
            trace.append({"code": "T-00", "text": "问题类型：%s（%s）" % (
                intent["name"] if intent else "未启用", intent_why)})
            LOG.info("[%s] T-00 类型 | %s | %s | %.2fs", rid, (intent or {}).get("name", "未启用"),
                     intent_why, time.time() - t_par)

            # ── 对话式问诊（ADR-0022 两官试点 → ADR-0045 题型分流）────────
            # 问诊官：跳过表单——问什么、何时收口由剧本在 chat 侧驱动；
            # 类型判定已前置，进不进问诊由题型门（resolve_flow → F-04）定；
            # 进了问诊的题把类型注入剧本当走法提示（软分流，P2 2026-11-30）。
            # 档案口径（用户专项要求）：档案进上下文、档案已有的不反问、
            # 冲突先口头问「按哪个算」，裁决只进会话（对话永不写回档案）。
            # 请求级对话形态（ADR-0036）：auto/consult/direct，缺省与非法值按 auto。
            flow, flow_note, flow_code = consult.resolve_flow(
                cfg, agent, data, primary=(intent or {}).get("id"),
                intent_why=intent_why, ask_round=ask_round)
            if flow_code:
                trace.append({"code": flow_code, "text": flow_note})
                LOG.info("[%s] %s %s", rid, flow_code, flow_note)
            if flow == "consult":
                cc = consult.consult_cfg(cfg)
                # `_` 内部状态（待决冲突/已裁决）跨轮接回：通用回灌只搬家长说的信息
                consult.restore_internal(ctx, sess_ctx)
                mode = consult.resolve_pending(question, ctx, trace)
                # mask 跟着已裁决口径持续生效，不只裁决当轮：
                # mine/unsure = 整档案退出这场问诊的每一轮（ADR-0022 决策 3：
                # 按刚说的 → 后续各轮不再引用档案里的任何信息）
                stored = ctx.get("_conflict")
                mask = ["*"] if (mode in ("mine", "unsure")
                                 or stored in ("mine", "unsure")) else []
                note = consult.conflict_note(ctx, child)
                pend = consult.pending_conflict(question, child, ctx)
                pend_inst = ""
                if pend:
                    # 待决冲突交给顾问在对话里问「按哪个算」；chat 侧带指令优先处理
                    ctx["_pending_conflict"] = pend[0]
                    pend_inst = consult.pending_instruction(pend[0], ctx)
                    trace.append({"code": "P-06", "text": "档案冲突（问诊，口头裁决）：档案%s与本次说法不一致，已交顾问在对话里确认按哪个算" % pend[0]["label"]})
                LOG.info("[%s] C-00 问诊模式 | 专家=%s | 轮次=%d/%d | 待决冲突=%s | 裁决=%s | 剧本=%s",
                         rid, agent["name"], ask_round + 1, cc["max_rounds"],
                         "、".join(u["key"] for u in pend) or "-",
                         mode or "-", "ok" if consult.load_playbook(agent).strip() else "缺失")
                # P2（2026-11-28）类型注入：首轮判一次类型（want_ask=False 只判类型，结果
                # 进 INTENT_CACHE）；chat/报告侧按 messages 首条 user 取同一主诉吃缓存，
                # 零额外调用。类型只作剧本分流提示——剧本自己有最终裁量权。
                intent, intent_why = None, ""
                if ask_round <= 0:
                    intent, intent_why = _detect(question, cfg, child, agent, want_ask=False)
                    LOG.info("[%s] T-00 类型（问诊首轮）| %s | %s", rid,
                             (intent or {}).get("name", "未启用"), intent_why)
                return self._json({
                    "agent": _public_agent(agent),
                    "trace": trace,
                    "slots": slots,
                    "missing": [s["key"] for s in missing],
                    "form": None,
                    "post_form": None,
                    "answer_mode": None,
                    "profile_mask": mask,
                    "answer_note": note,
                    "flow": "consult",
                    "flow_note": "",
                    "pending_conflict": pend_inst,
                    "consult": {"round": ask_round + 1, "max_rounds": cc["max_rounds"]},
                    "evidence": evidence,
                    "coverage": coverage,
                    "retrieval": coverage.get("retrieval") or {},
                    "evidence_pool": [{
                        "id": it.get("id"),
                        "title": it.get("title"),
                        "source": it.get("source"),
                        "score": it.get("score"),
                        "section_title": it.get("section_title") or "",
                        "chunk_id": it.get("chunk_id") or "",
                        "content": str(it.get("content") or "")[:200],
                    } for it in (pool or [])],
                    "gate": gate,
                    "kind": kind,
                    "child_brief": child_brief(child),
                    "intent": {"id": intent["id"], "name": intent["name"]} if intent else None,
                    "session_context": ctx,
                    "mode": "mock" if not llm_ready(cfg) else "real",
                    "rag_source": ev_src,
                    "suggestion": "跳过" if missing else "",
                })

            # 追问规划用的 llm_ask / ack / tree 已在类型判定前置段（ADR-0045）产出。
            ask_fields, post_form, trigger, mask = [], None, "无", []
            # 「举例/别人家孩子」「还不确定」跨轮有效（ADR-0015）：上一轮裁决过、这一轮
            # 没重新裁决时，档案仍要整块退出，不能下一轮就悄悄用回来
            if (ctx or {}).get("_conflict") in ("mine", "unsure"):
                mask = ["*"]
            if not restricted:
                ask_fields = plan_clarify(intent, question, child, answered=answered,
                                          llm_ask=llm_ask, ask_round=ask_round, tree=tree)
                # 树是问诊的状态机：这一轮算出的树要带回下一轮，否则每轮都从零建树，
                # 「先问根、再问子」的依赖顺序会丢。
                if tree:
                    ctx["_tree"] = tree
                if max_rounds <= 0:
                    ask_fields = []
            if extra:
                filled = 0
                for k, v in extra.items():
                    if not v:
                        continue
                    if k.startswith("冲突："):
                        field = k[len("冲突："):]
                        _apply_conflict(field, v, question, child, slots, ctx, trace, decided=sess_grade)
                        # 按我刚说的/还不确定 = 举例或别人家的孩子：整档案不进上下文
                        #（ADR-0015，用户口径：不按档案走就完全不结合档案），
                        # 生成侧看到 "*" 时把档案整块拿掉。
                        # 只有「举例/别人家孩子」与「还不确定」才整档案屏蔽；
                        # 「这次就按这个年级看」只换年级口径，档案其余信息照用（ADR-0046）
                        _v = str(v)
                        if _v.startswith("还不确定") or (_v.startswith("按我刚说的")
                                                         and ("举例" in _v or "别人家" in _v or "别的孩子" in _v)):
                            mask.append("*")
                        filled += 1
                        continue
                    slots[k] = v
                    ctx[k] = v
                    filled += 1
                missing = [s for s in missing if not extra.get(s["key"])]
                if restricted:
                    trace.append({"code": "S-03", "text": "家长补充 %d 项（本会话上下文，不写档案）" % filled})
                elif ask_round >= max_rounds or not ask_fields:
                    # 到轮次上限或模型认为信息够用：出方案，不再打断
                    ask_fields = []
                    trace.append({"code": "S-03", "text": "家长补充 %d 项（本会话上下文，不写档案），追问结束" % filled})
                else:
                    trace.append({"code": "S-03", "text": "家长补充 %d 项（本会话上下文，不写档案），第 %d 轮继续问 %d 条" % (
                        filled, ask_round + 1, len(ask_fields))})
                LOG.info("[%s] S-03 家长补充 %d 项：%s | 追问轮次=%d/%d | 本轮追问=%d 条",
                         rid, filled, json.dumps(extra, ensure_ascii=False),
                         ask_round, max_rounds, len(ask_fields))

            grade_conflict_note = ""
            if restricted:
                # 三段判定：冲突（只问一题）→ 条件核对（先答后问）→ 其余一律不问
                cond = bool(policy.get("condition", True)) and condition_mode(question, agent, cfg)
                conf_fields = []
                if force_answer or ask_round >= max_rounds:
                    ask_fields, post_form, trigger = [], None, "无"
                elif mask:
                    # 本轮刚裁决完冲突，按新口径答；条件核对留到下一轮
                    ask_fields, post_form, trigger = [], None, "冲突"
                elif gap_keys:
                    # 已经核完现状：这一轮只给缺口与补齐动作，不再问
                    ask_fields, post_form, trigger = [], None, "条件"
                else:
                    if policy.get("conflict", True):
                        conf_fields = ask_conflict(question, child, answered, decided=sess_grade)
                    # 年级冲突不在表单里弹选项（2026-12-03 用户要求统一）：第一次问在 DEEP 对话里，
                    # 后面再换年级也该在对话里问，同一个问题不该两副面孔。这里只把问题挂到气泡上，
                    # 家长下一句怎么说，由对话里的裁决识别（AI 直接回答 / DEEP 问诊 resolve_pending）。
                    _grade_conf = [f for f in conf_fields if f.get("_field") == "grade"]
                    if _grade_conf:
                        conf_fields = [f for f in conf_fields if f.get("_field") != "grade"]
                        _gc = _grade_conf[0]
                        grade_conflict_note = str(_gc.get("label") or "")
                        _opts = "、".join(str(o) for o in (_gc.get("options") or []))
                        if _opts:
                            grade_conflict_note += "\n（可以这样答：%s）" % _opts
                        trace.append({"code": "S-04", "text": "年级口径冲突改为对话里问：%s" % grade_conflict_note.split("\n")[0]})
                    if conf_fields:
                        ask_fields, trigger = conf_fields[:1], "冲突"
                    elif cond:
                        post_form, trigger = {"type": "condition_check", "round": 1}, "条件"
                LOG.info("[%s] P-06 追问触发=%s（policy=restricted）| 冲突=%d 条 | 条件命中=%s | 已核对=%d 项",
                         rid, trigger, len(conf_fields), "是" if cond else "否", len(gap_keys))

            # 冲突裁决的口径说明（ADR-0015/0055）：裁决发生在 prepare，生成侧只执行这份 note。
            # mask 里的 "*" 表示整档案不进上下文（举例/别家孩子）。
            answer_note = ""
            # ADR-0075：检索服务降级时显式压一道，禁止使用示例/模拟资料、禁止编引用
            # 编号与具体名词。coverage=degraded 已进提示词，这里再兜一次，避免模型
            # 在长提示词末尾把它漏掉（启动窗口内 503 曾静默拿示例资料硬答）。
            if ev_src == "rag-degraded":
                answer_note = ("本轮检索服务暂不可用：不得使用任何示例或模拟资料，"
                               "不得编造引用编号、书名、人名等具体名词，"
                               "只给家长通用判断方法与需要自行核实的信息清单。")
            cmode = (ctx or {}).get("_conflict")
            if cmode == "grade":
                gv = str((ctx or {}).get("grade") or sess_grade or "").strip()
                go = str(child.get("grade") or "未填")
                if gv:
                    # ADR-0056：家长明确说了「现在三年级」就直接按它答（用户拍板），
                    # 这时不是「裁决后确认」而是「家长本次说明」——措辞要如实，
                    # 否则模型会在答案里写「家长已确认」，家长根本没确认过。
                    _said = gv + "（家长本次说明）" in str((slots or {}).get("grade") or "")
                    answer_note = (
                        "%s：本题按「%s」作答（档案记的是「%s」，档案不改）。"
                        "年级相关的路径、时间窗口、科目门槛、教材与篇目一律按「%s」推算；"
                        "区县、选科、兴趣等其余信息仍用档案。第一句写明「按您说的 %s 算」。"
                        % ("家长这次说的是" if _said else "家长已确认",
                           gv, go, gv, gv))
            elif cmode in ("mine", "unsure", "both"):
                pairs = [(str(ctx.get(f) or "").strip(), str(child.get(f) or "未填"))
                         for f in ("grade", "district") if str(ctx.get(f) or "").strip()]
                if pairs:
                    nv = "、".join(p[0] for p in pairs)
                    ov = "、".join(p[1] for p in pairs)
                    if cmode == "mine":
                        answer_note = (
                            "家长确认：问题里的孩子不是档案里的这个孩子（在举例或说别家孩子）。"
                            "本次完全不使用档案——不得引用档案里的年级、区县、时间轴等任何信息，"
                            "按问题原样作答；第一句写明「按您说的 %s 算」。" % nv)
                    elif cmode == "unsure":
                        answer_note = (
                            "家长还没确认按哪个口径：先按问题里说的「%s」作答，同样不使用档案；"
                            "第一句写明「先按您说的 %s 算——档案里记的是「%s」，"
                            "若档案过时请到「档案」页更新（对话里不会改档案）」。" % (nv, nv, ov))
                    else:
                        answer_note = (
                            "家长要求两种口径都答：先按「%s」写完整一版，标题行注明「按 %s 算」；"
                            "再按档案「%s」写完整一版，标题行注明「按 %s 算」。"
                            "两版结论都要完整可执行，不许只写「视情况而定」；"
                            "两版合计字数可放宽到常规上限的一倍。" % (nv, nv, ov, ov))

            # ── 学段口径（ADR-0052/0053/0055）──────────────────────────
            # 口径以 plan_target 为唯一来源：它先问 explicit_grade（作答口径的权威
            # 判定），再问列举/学段词，最后才用档案——**作答口径与检索目标永远同源**。
            # 上一版这里用 question_span 判口径、plan_target 判检索，两套判定在
            # 「我的孩子现在三年级…」（档案高二）这句上给出相反结论：答案写「按您说的
            # 三年级算」，检索却发「高二 语文 必修 选择性必修…」，检回的高二证据被
            # 禁止挪用，模型只能退回换个年级也成立的通用框架（2026-12-07 实测两轮）。
            _pt_src = (dp_tgt or {}).get("src") or ""
            _pt_g = "、".join((dp_tgt or {}).get("grades") or [])
            _pt_span = (dp_tgt or {}).get("span") or ""
            # 直答轮只在「目标来自问题」时写口径（家长明说了年级，答案必须交代）；
            # 目标来自档案时不用交代——那是默认口径，写出来反而像在解释
            if _pt_span and (_pt_src == "question" or dp_on):
                _label = _pt_g or _pt_span
                if _pt_src == "profile":
                    _seg = ("本题家长没另说年级，就按【孩子档案】里的年级（%s）作答与检索，"
                            "正文所有安排都以这个年级为准，不写「如果孩子是高一／初三则…」"
                            "这类多档并列，也不写「先说明一点」调和句。" % _label)
                else:
                    # 问题自带年级（含跨档案学段的「现在三年级」）：按问题这个年级答与检索。
                    _seg = ("本题按家长说的 %s 作答与检索：正文一律按%s口径写，时间轴/升学节点"
                            "也按%s推算；【孩子档案】里的年级与时间轴是另一个口径，不要引用到本题"
                            "（不提档案年级、不写「档案里孩子是…」「先说明一点」这类调和句）。"
                            % (_label, _pt_span, _pt_span))
                answer_note = (answer_note + "；" + _seg) if answer_note else _seg
            elif (dp_span or {}).get("span"):
                # 非「家长明说年级」的问题学段口径（列举/学段词，照 ADR-0052）
                _g = "、".join(dp_span.get("grades") or [])
                _seg = ("本题问的是%s%s，正文一律按%s口径写，时间轴/升学节点也按%s推算；"
                        "【孩子档案】里的年级与时间轴是另一个孩子的口径，不要引用到本题，"
                        "也不要写「先说明一点」「档案里孩子是…」这类调和句。"
                        % (dp_span["span"], ("（%s）" % _g) if _g else "",
                           dp_span["span"], dp_span["span"]))
                answer_note = (answer_note + "；" + _seg) if answer_note else _seg
            elif _pt_span and _pt_src == "profile" and _direct_search_on:
                # 直答预检轮（目标来自档案）：告诉模型证据就是这个年级的，
                # 别写成「如果孩子是高三…」这种并列，也别退回通用框架
                _seg = ("本题按【孩子档案】的年级（%s）作答，【参考资料】里补充的就是这个年级"
                        "的假期安排与教材内容：能用的逐条落进正文（篇目、每天多少量写清），"
                        "不写「如果孩子是高一／初三则…」这类多档并列。" % _pt_g)
                answer_note = (answer_note + "；" + _seg) if answer_note else _seg
            if dp_on and not dp_cfg.get("specificity", True):
                # 旧版详细任务（ADR-0052/0053）只在 specificity 关闭时保留；
                # 打开后由 plugins/learning/prompt_detail_plan.md 接管骨架，
                # 不再往通用提示词尾部追加通用任务（ADR-0055 D12）。
                # =安排/教材），不下任务模型只会引数字或复述通用框架——实测
                # 首版只引课标数字，第二版给了「条件清单/自查」这类可套任何年级
                # 的范式（家长原话：「放高一高三初一初二初三都可套用」）。
                _gt = _pt_g or _pt_span
                _task = ("这是家长要的详细版，必须完全针对%s来写："
                         "①把【参考资料】里标「本篇属安排类」的网络内容（这个年级的假期怎么排、"
                         "每天多少时间、每周做多少篇）落成按周/按天的执行表，写清每天各时段做什么、"
                         "每周完成量；②把标「本篇属教材类」的内容（必背篇目、文言文/古诗篇名、"
                         "知识点、书目）逐条排进对应周次，写明篇名与作者。"
                         "只能写%s这个年级真实存在的内容：资料里没提到这个年级、只提了别的年级的，"
                         "不要挪用过来；编不出来就写「这一项以学校本学期课本为准」，"
                         "不要用「先自查条件清单」「按板块补短板」这类换个年级也成立的通用框架凑字数。"
                         "篇目、数字、书目只能来自资料，资料没有的不编。" % (_gt, _gt))
                answer_note = (answer_note + "；" + _task) if answer_note else _task

            # W-08 收口（ADR-0073 遗留，2026-12-10）：非政策题交模型通识时，
            # 本地证据只许当背景看——防「拿选科政策文件答教养题」把视角带偏
            # （2.4 实测：「纠结怎么办」答成「先锁专业门槛」）。走 answer_note
            # 通道（前端已回传），生成侧直接读到，不新增请求体字段。
            # ADR-0099 阶段二：届别护栏 G-19（ADR 见 0099）。只在本轮有效年级的毕业届
            # 晚于资料最新年份、且题目碰时间/官方缺项是时间/证据含往届明确日期时触发。
            # 高一/高二问调整选科再加「校内走班 vs 高考报名变更」两条路径区分。
            _guard = _cohort_guard(
                str((slots or {}).get("grade") or ""), school_year(), question,
                evidence, None,
                _pgap_ctx if web_trig == "answer-partial" else "",
                search_query=search_query)
            if _guard:
                trace.append({"code": "G-19",
                              "text": "届别护栏：按 %d 届%s 作答（%s）" % (
                                  _guard["year"], _guard["grade"], "、".join(_guard["reasons"]))})
                LOG.info("[%s] G-19 届别护栏 | 按 %d 届%s 作答 | 资料最新年份=%s | 依据=%s",
                         rid, _guard["year"], _guard["grade"],
                         max(_evidence_years(evidence) or [0]), "、".join(_guard["reasons"]))
                _gseg = _guard["note"]
                answer_note = (answer_note + "；" + _gseg) if answer_note else _gseg
                # target_year 槽位同步重算：把有效年级代入 derived_slot_value（保留
                # 小升初/中考/高考的学段分支，不能裸用高中公式）。
                _eff_child = dict(child or {})
                _eff_child["grade"] = _guard["grade"]
                _new_ty = derived_slot_value({"key": "target_year"}, question, _eff_child)
                if _new_ty:
                    slots["target_year"] = "%s（按年级推算）" % _new_ty
            # ADR-0099 阶段三收口：W-15 的软口径（不拒答、不改 E-08、不删证据）
            if _web_gap_note:
                answer_note = (answer_note + "；" + _web_gap_note) if answer_note else _web_gap_note
            # ADR-0100：把确定性校验结果交给生成侧做必写声明/旧届标注/制度与状态后验。
            try:
                coverage = dict(coverage or {})
                coverage["answer_gate"] = {
                    "mode": _scope_info.get("mode") or "",
                    "mismatch_items": _scope_info.get("mismatch_items") or 0,
                    "mismatches": _scope_info.get("mismatches") or [],
                    "web_gap": ({"missing": _pgap_ctx} if _web_gap_note else {}),
                    "cohort": _guard or {},
                }
            except Exception as _aud_exc:
                LOG.warning("[%s] ADR-0100 审计元数据组装失败：%s", rid, str(_aud_exc)[:120])

            if ev_bg_note:
                _bgseg = ("本题是教养/方法类问题，不需要官方知识或政策：【参考资料】只作背景理解，"
                          "正文一律不得出现引用编号与网址，资料里的数字、比例、名单不得照搬；"
                          "用你自己的通识给方法、判断标准与自查清单，第一句直接给结论，"
                          "不要提资料库、检索、覆盖范围")
                answer_note = (answer_note + "；" + _bgseg) if answer_note else _bgseg

            answer_mode = None
            if restricted and not force_answer:
                if gap_keys:
                    answer_mode = "gap"
                elif post_form:
                    answer_mode = "criteria"

            # 检索、时效闸门与免责分级已在判定之前完成（检索先行）。

            form = None
            if ask_fields:
                if ask_round > 0:
                    title = "还想再确认 %d 件事" % len(ask_fields)
                    hint = ("刚才的回答已经记下，只留本会话、不写档案。"
                            "这一轮问的是上一轮答案牵出来的下一层，答完就出方案。")
                else:
                    title = "先确认这 %d 件事" % len(ask_fields)
                    hint = ("每题都给了默认答案，认可的直接点「下一步」，不用逐条改；"
                            "有不同意的再改。完全不想答可以跳过，我按默认走下去。")
                form = {
                    "title": title,
                    "hint": hint,
                    "fields": ask_fields,
                    "round": ask_round + 1,
                    "ack": ack,
                }
            for f in ask_fields:
                how = ("默认：%s" % f["rec"]) if f.get("rec") else "未给默认值"
                trace.append({"code": "P-06", "text": "追问「%s」（%s）" % (f["label"], how)})
            if tree:
                LOG.info("[%s] P-06 决策树 %d 项：%s", rid, len(tree),
                         "；".join("%s%s" % (n["d"], ("←" + n["dep"]) if n.get("dep") else "")
                                  for n in tree))
            LOG.info("[%s] P-06 第 %d 轮前沿 %d 条：%s", rid, ask_round + 1, len(ask_fields),
                     "；".join("%s[%s]→%s" % (f["key"], f.get("layer"), f.get("rec") or "-")
                              for f in ask_fields) or "不追问")
            if ack:
                LOG.info("[%s] P-06 回执：%s", rid, ack)

            if ctx:
                LOG.info("[%s] S-06 会话上下文 %d 项（不写档案）：%s", rid, len(ctx),
                         json.dumps(ctx, ensure_ascii=False))
            LOG.info("[%s] P-05 澄清表单=%s | 回答模式=%s | 准备完成 %.2fs",
                     rid, ("下发表单 %d 项" % len(ask_fields)) if ask_fields
                     else ("作答后核对" if post_form else "不追问"),
                     answer_mode or "-", time.time() - t_req)

            # 候选池与账本：只给接口，不进界面。界面说「资料里没有」时，
            # 这份明细能分清是库里真没有，还是被限流/覆盖判定筛掉了。
            evidence_pool = [{
                "id": it.get("id"),
                "title": it.get("title"),
                "source": it.get("source"),
                "score": it.get("score"),
                "section_title": it.get("section_title") or "",
                "chunk_id": it.get("chunk_id") or "",
                "content": str(it.get("content") or "")[:200],
            } for it in (pool or [])]

            return self._json({
                "agent": _public_agent(agent),
                "trace": trace,
                "slots": slots,
                "missing": [s["key"] for s in missing],
                "form": form,
                "post_form": post_form,
                "answer_mode": answer_mode,
                "profile_mask": mask,
                "answer_note": answer_note,
                "grade_conflict_note": grade_conflict_note,
                "flow": flow,
                "flow_note": flow_note,
                "evidence": evidence,
                "coverage": coverage,
                "retrieval": coverage.get("retrieval") or {},
                "evidence_pool": evidence_pool,
                "gate": gate,
                "kind": kind,
                "child_brief": child_brief(child),
                "intent": {"id": intent["id"], "name": intent["name"]} if intent else None,
                "session_context": ctx,
                "mode": "mock" if not llm_ready(cfg) else "real",
                "rag_source": ev_src,
                "suggestion": "跳过" if missing else "",
                # 详细规划追问（ADR-0052）：只在 learning + 直答 + 问题含规划词 +
                # 非详细版轮注入；措辞从配置下发，前后端不双维护。DEEP 问诊流不走
                # L5 骨架尾章，天然不出这条（用户拍板）。
                "deep_plan_offer": bool(
                    dp_cfg.get("enabled", True) and not dp_on
                    and agent.get("id") == "learning" and flow == "direct"
                    and any(k in question for k in (dp_cfg.get("keywords") or []))),
                "deep_plan_text": str(dp_cfg.get("offer_text") or ""),
            })

        if path == "/api/checklist":
            data = self._body()
            question = (data.get("question") or "").strip()
            rid = qclog.bind(data.get("qid"), question)
            evidence = data.get("evidence") or []
            items = checklist_from_model(question, evidence, cfg)
            if items:
                LOG.info("[%s] P-08 条件清单 %d 项：%s", rid, len(items),
                         "、".join(i["label"] for i in items))
            else:
                LOG.info("[%s] P-08 条件清单为空：不追问", rid)
            return self._json({"items": items})

        if path == "/api/chat/stream":
            t_gen = time.time()
            data = self._body()
            question = (data.get("question") or "").strip()
            # 详细规划轮（ADR-0052）：追问文本「给出更详细的计划」不含学科/年级，
            # 生成侧同样按原问题判型、组提示词（evidence 里已带 prepare 检的教材 web 证据）。
            _dp_ref = str((data.get("deep_plan") or {}).get("ref_question") or "").strip()
            if _dp_ref and (((cfg.get("intent") or {}).get("deep_plan") or {}).get("enabled", True)):
                question = _dp_ref
                _dp_chat = True
            else:
                _dp_chat = False
            rid = qclog.bind(data.get("qid"), question)
            # ── 内容安全闸门（stream 侧，与 prepare 侧同一份规则）────────────
            # prepare 已拦过的请求不会走到这里；但 prepare 返回 form=null 时前端
            # 会直连 stream，且流式入口可被独立调用，这一层不能省。
            # 命中即推固定文案 + done，不走模型（省一次生成、也避免模型改写文案）。
            _sg2 = safety.screen(question) if (cfg.get("app") or {}).get("safety_gate", True) else None
            if _sg2:
                LOG.warning("[%s] SAFE-01 安全闸门拦截(stream) | 档位=%s | %s",
                            rid, _sg2["tier"], qclog.brief(question, 30))
                self._sse_start()
                self._sse_send({"t": _sg2["reply"]})
                self._sse_send({"done": True})
                LOG.info("[%s] G-10 生成完成 | 安全闸门固定文案 | 输出=%d字",
                         rid, len(_sg2["reply"]))
                return
            if _dp_chat:
                LOG.info("[%s] DP-01 生成侧按原问题重排：%s", rid, qclog.brief(question, 24))
            agent_id = data.get("agent_id") or "general"
            slots = data.get("slots") or {}
            evidence = data.get("evidence") or []
            coverage = data.get("coverage") or {}
            gate = data.get("gate") or {}
            kind = data.get("kind") or "GENERAL"
            profile = data.get("profile") or read_json(PROFILE_PATH, {})
            child = with_current_grade(active_child(profile))
            # 冲突裁决的执行端：mask 里的 "*" = 整档案不进上下文（举例/别家孩子，ADR-0015）；
            # 字段级 mask 是旧口径（只剔除冲突字段），保留兼容。
            mask = [k for k in (data.get("profile_mask") or []) if k]
            if "*" in mask:
                child_for_prompt = {}
            else:
                child_for_prompt = {k: v for k, v in (child or {}).items() if k not in mask}
            # 口径以 prepare 组好的 answer_note 为准（四分支的完整指令在那一侧）；
            # 没带 note 时退回旧版兜底（老会话、直发）
            note = (data.get("answer_note") or "").strip()
            if not note and mask:
                vals = [str(slots.get(k) or "").replace("（本会话）", "").strip() for k in mask if k != "*"]
                vals = [v for v in vals if v]
                if vals:
                    v = "、".join(vals)
                    note = ("家长刚才说的与档案不一致，本次按「%s」算，档案里的旧值不再使用；"
                            "第一句必须写明「按您说的 %s 算」。" % (v, v))
            if not note:
                kept = [str(v).replace("（以档案为准）", "").strip() for v in slots.values()
                        if str(v).endswith("（以档案为准）")]
                kept = [v for v in kept if v]
                if kept:
                    v = "、".join(kept)
                    note = ("家长已确认按档案算（%s），问题里提到的不同值不采用；"
                            "第一句必须写明「按档案的 %s 算」。" % (v, v))
            answer_mode = (data.get("answer_mode") or "").strip() or None
            agents = load_experts(cfg=cfg)
            agent = next((a for a in agents if a["id"] == agent_id), agents[-1] if agents else {})
            # 生成侧也判型（吃 prepare 写入的按题缓存，不重发判定模型）：
            # 题型门在 chat 侧同样生效（ADR-0045），问诊轮 ask_round>0 锚定不重判。
            intent, intent_why = detect_intent(question, cfg, child, agent)
            LOG.info("[%s] T-00 类型（生成侧）| %s | %s", rid,
                     (intent or {}).get("name", "未启用"), intent_why)
            flow, flow_note, flow_code = consult.resolve_flow(
                cfg, agent, data, primary=(intent or {}).get("id"),
                intent_why=intent_why, ask_round=max(0, int(data.get("ask_round") or 0)))
            if flow_code:
                LOG.info("[%s] %s %s", rid, flow_code, flow_note)
            if flow == "consult":
                # 问诊官（或请求强制深度）：不走类型骨架，剧本 + 对话历史直接驱动这一轮
                try:
                    return self._chat_consult(cfg, rid, data, question, agent, child_for_prompt,
                                              slots, evidence, coverage, gate, kind, note, t_gen)
                except ConsultFallback as exc:
                    # F-02：开口前失败 → 落标准流重答，回答开头说明一句
                    LOG.warning("[%s] F-02 DEEP 回退标准流：%s", rid, exc)
                    fallback_note = "DEEP 暂时不可用，先给您直接回答"
                    note = ((note + "；") if note else "") + fallback_note + \
                        "；第一句必须写明这句说明，再按本题正常回答。"
            first_at = [None]
            out_chars = [0]
            out_text = []

            LOG.info("[%s] ─────── 生成请求 | 专家=%s | 片段=%d 条 | 网关=%s | 免责=%s | 模式=%s | 屏蔽档案=%s",
                     rid, agent["name"], len(evidence), gate.get("status"), kind,
                     answer_mode or "-", ",".join(mask) or "-")
            # ADR-0055：详细规划轮重建 PlanBrief + 课程地图，换专用骨架；
            # 生成后先过 plan_check，不再让通用答案直接流给家长。
            _dp_brief = None
            _dp_cur = []
            _dp_cfg_chat = ((cfg.get("intent") or {}).get("deep_plan") or {})
            if _dp_chat and _dp_cfg_chat.get("specificity", True):
                _pt_chat = plan_target(question, child_for_prompt)
                _dp_brief = plan_brief.build_brief(question, child_for_prompt, _pt_chat)
                _dp_cur = curriculum_map.for_brief(_dp_brief)
            _detail_mode = "detail_plan" if _dp_brief else answer_mode
            _pre = None
            # ADR-0059：先开流再生成。详细版整条链（DSH→本地→适配器）最坏可拖到分钟级，
            # 放在 _sse_start 之后家长端连接迟迟不建立、中途断线只能干等；先开流（前端
            # 等待气泡继续轮换生活化文案），生成完照旧 12 字/帧伪流式推送。
            self._sse_start()
            # ── 通用入口多维拆分（ADR-0085）：子答案 → 汇总 → 保真校验 → 伪流式 ──
            # 失败/异常返回 False 时继续走下面现有标准单链路（合并证据 + 主专家已就绪）。
            _split_in = data.get("split")
            if (_split_in and isinstance(_split_in, list) and len(_split_in) >= 2
                    and llm_ready(cfg)):
                try:
                    if self._chat_split(cfg, rid, (data.get("qid") or ""), question,
                                        child_for_prompt, _split_in, evidence, t_gen,
                                        coverage=coverage):
                        return
                except (BrokenPipeError, ConnectionResetError):
                    LOG.warning("[%s] G-11 客户端断开，生成中断（拆分链路）", rid)
                    return
                except Exception as exc:
                    LOG.warning("[%s] D-04 拆分生成异常，回退单路：%s", rid, str(exc)[:160])
            if llm_ready(cfg):  # 生成侧沿用 prepare 写入的类型缓存，不重发判定模型

                try:
                    messages = build_messages(question, agent, child_for_prompt, slots, evidence,
                                              gate, kind, intent, coverage, mode=_detail_mode,
                                              note=note, brief=_dp_brief, curriculum=_dp_cur)
                except Exception as exc:
                    # 开流后不能再裸抛（前端会半截挂死），按 G-09 口径推错误文案收流
                    LOG.warning("[%s] G-09 提示词组装失败：%s", rid, exc)
                    self._sse_send({"error": "%s" % exc})
                    msg = ("\n\n> **这次没能生成回答。** 模型服务返回：%s\n>\n"
                           "> 直接再发一次同样的问题即可重试。\n" % exc)
                    self._sse_send({"t": msg})
                    self._sse_send({"done": True})
                    return
                sys_len = sum(len(m.get("content") or "") for m in messages)
                ev_len = sum(len(e.get("content") or "") for e in evidence)
                _cands = llm_candidates(cfg)
                _name, _llm = _cands[0] if _cands else ("main", {})
                LOG.info("[%s] P-07 提示词 | 总 %d 字 | 其中参考片段 %d 字 | 模型=%s（%s）| mode=%s",
                         rid, sys_len, ev_len, _llm.get("model"),
                         "主" if _name == "main" else "备用", _detail_mode or "None")
                if _dp_brief:
                    try:
                        _pre = plan_pipeline.generate(cfg, rid, messages, _dp_brief,
                                                      evidence, _dp_cur)
                    except Exception as exc:
                        LOG.warning("[%s] DP-12 详细规划生成异常，回退流式：%s", rid, exc)
                    if _pre:
                        LOG.info("[%s] DP-12 详细规划生成 | engine=%s | ok=%s | gap=%s | failed=%s",
                                 rid, _pre.get("engine"), _pre.get("ok"), _pre.get("gap"),
                                 "；".join((_pre.get("result") or {}).get("failed") or [])[:300])

            try:
                if llm_ready(cfg):
                    # ADR-0044：空输出保底。模型正常结束却一个字都没返回时（不是异常），
                    # 自动重试一次；仍为空就推兜底文案——不让家长看到空白页面。
                    # 两条路径都记 G-17；异常仍走 G-09，不重复兜底。
                    _pre_text = (_pre or {}).get("text") or ""
                    # ADR-0062：流式链接守卫，同问诊流——白名单外的自造网址边收边剥
                    _guard = LinkGuard(evidence)
                    for _att in (1, 2):
                        _trim = OpenTrim((intent or {}).get("opening_max"), rid)
                        try:
                            _pieces = ([_pre_text[i:i + 12]
                                        for i in range(0, len(_pre_text), 12)]
                                       if _pre_text else llm_stream_iter(cfg, messages))
                            for piece in _pieces:
                                if first_at[0] is None:
                                    first_at[0] = time.time() - t_gen
                                    LOG.info("[%s] G-08 首字到达 %.1fs", rid, first_at[0])
                                _safe = _guard.feed(_trim.feed(piece))
                                if not _safe:
                                    continue
                                out_chars[0] += len(_safe)
                                out_text.append(_safe)
                                self._sse_send({"t": _safe})
                            _head_tail = _trim.flush()
                            _safe_head = _guard.feed(_head_tail) if _head_tail else ""
                            if _safe_head:
                                out_chars[0] += len(_safe_head)
                                out_text.append(_safe_head)
                                self._sse_send({"t": _safe_head})
                            _tail_guard = _guard.flush()
                            if _tail_guard:
                                out_chars[0] += len(_tail_guard)
                                out_text.append(_tail_guard)
                                self._sse_send({"t": _tail_guard})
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
                            out_text.append(msg)
                            self._sse_send({"t": msg})
                            break
                        if out_chars[0] or _att == 2:
                            break
                        LOG.warning("[%s] G-17 空输出：第 %d 次生成 0 字（finish 正常），自动重试一次", rid, _att)
                    if out_chars[0] == 0:
                        LOG.warning("[%s] G-17 空输出：重试后仍 0 字，推兜底文案", rid)
                        msg = ("\n\n> **这次模型没有返回内容。**\n"
                               ">\n"
                               "> 路由、检索和依据链都已经完成并保留在上面，直接再发一次同样的问题即可重试。\n")
                        out_chars[0] = len(msg)
                        out_text.append(msg)
                        self._sse_send({"t": msg})
                else:
                    LOG.info("[%s] G-08 未接入模型，走本地模拟回答", rid)
                    text = mock_answer(question, agent, child, slots, evidence, gate, kind)
                    out_chars[0] = len(text)
                    out_text.append(text)
                    for i in range(0, len(text), 8):
                        self._sse_send({"t": text[i:i + 8]})
                        time.sleep(0 if FAST else 0.014)
                _cc_note = _career_chain_note(question, cfg, "".join(out_text),
                                              agent_id=(agent or {}).get("id") or "")
                if _cc_note:
                    out_chars[0] += len(_cc_note)
                    out_text.append(_cc_note)
                    self._sse_send({"t": _cc_note})
                tail = append_official_links("".join(out_text), evidence, question,
                                             _profile_province_list(child_for_prompt),
                                             agent_id=(agent or {}).get("id") or "")
                if tail:
                    out_chars[0] += len(tail)
                    out_text.append(tail)
                    self._sse_send({"t": tail})
                # G-13：先校后报。不自洽就当场补一段确定性更正——
                # 流式已经把话说出去了，收不回来；但不能让一句「大典就是这么写的」
                # 带着不存在的编码留在页面上。没有依据就直说没有。
                # 数字白名单的合法补充源：档案原文 + 时间轴（「2028 年高考」是
                # 系统按年级算出来的，不在 profile.json 里，漏了会被 G-14 误报）
                _hay = (json.dumps(child_for_prompt or {}, ensure_ascii=False)
                        + child_brief(child_for_prompt or {}))
                _r = refcheck.report(rid, "".join(out_text), evidence,
                                     career=(agent.get("id") == "career"), extra=_hay)
                fix = refcheck.correction(rid, _r, evidence)
                if fix:
                    out_chars[0] += len(fix)
                    out_text.append(fix)
                    self._sse_send({"t": fix})
                nfix = refcheck.number_correction(rid, _r, evidence)
                if nfix:
                    out_chars[0] += len(nfix)
                    out_text.append(nfix)
                    self._sse_send({"t": nfix})
                # ADR-0088 G-12 超长：先裁剪再补要点——必须这个顺序，否则补写
                # 的那段会被紧接着的裁剪一并砍掉（2026-12-16 实测题②就是）。
                # 阈值用 intent.length_trim_chars（兜底 16000），**不用** intent.max_chars：
                # 后者是骨架里「简单版/每节字数」口径（选科课只有 440），拿来当全文
                # 上限会把正常 1800 字的答案砍成两段。
                _lim = int((cfg.get("intent") or {}).get("length_trim_chars") or 16000)
                if (cfg.get("intent") or {}).get("length_trim", True) and _lim >= 2000:
                    _full = "".join(out_text)
                    _trimmed, _did = answer_gate.trim_sections(_full, _lim, rid)
                    if _did:
                        out_text.clear()
                        out_text.append(_trimmed)
                        out_chars[0] = len(_trimmed)
                        self._sse_send({"set": _trimmed})
                # ADR-0088 G-18：必答要点。提示词写了「每条都要给」，模型仍会漏
                # （2026-12-16 实测三条标准要点，题②漏「适配谁」、题③给反方向）。
                # 要点组配在 config.json → intent.point_groups，代码只校验既不发明也不松告。
                _pts_cfg = cfg.get("intent") or {}
                if _pts_cfg.get("points_check", True) and llm_ready(cfg):
                    try:
                        _checked, _miss = answer_gate.check_points(
                            _pts_cfg, question, "".join(out_text))
                        if _checked:
                            LOG.info("[%s] G-18 要点校验 | 本组要点=%d | 命中=%d",
                                     rid, _checked, _checked - len(_miss))
                        if _miss:
                            _names = "、".join(m["id"] or m["desc"] for m in _miss)
                            LOG.warning("[%s] G-18 要点缺失 | 缺 %s", rid, _names)
                            _add = ""
                            if _pts_cfg.get("points_rewrite", True):
                                _add = llm_complete(
                                    cfg, answer_gate.rewrite_prompt(
                                        question, "".join(out_text), _miss),
                                    max_tokens=900, temperature=0.2)
                                _add = (_add or "").strip()
                            if _add:
                                # 插在尾章之前：补写挂在「下一步可以问」后面
                                # 会让尾章不再是尾章，页面上的推荐问题也跟着糊。
                                _whole = answer_gate.insert_before_tail(
                                    "".join(out_text), "## 这几点也需要一并看\n" + _add)
                                out_text.clear()
                                out_text.append(_whole)
                                out_chars[0] = len(_whole)
                                self._sse_send({"set": _whole})
                                LOG.info("[%s] G-18 要点补齐 | 补 %d 字", rid, len(_add))
                            else:
                                LOG.warning("[%s] G-18 要点补齐失败，正文不改（缺失已留痕）", rid)
                    except Exception as exc:
                        LOG.warning("[%s] G-18 要点校验异常：%s", rid, str(exc)[:160])
                # ADR-0100：终稿确定性收口（内部词/制度隔离/状态条件化/必写声明/旧届标注）。
                _fin, _finfo = answer_gate.finalize_answer(
                    question, "".join(out_text), evidence, note,
                    (coverage or {}).get("answer_gate"), child_for_prompt, rid=rid,
                    context=json.dumps(data.get("session_context") or {}, ensure_ascii=False))
                if _fin != "".join(out_text):
                    out_text[:] = [_fin]
                    out_chars[0] = len(_fin)
                    self._sse_send({"set": _fin})
                self._sse_send({"done": True})
                LOG.info("[%s] G-10 生成完成 | 首字=%s | 总耗时=%.1fs | 输出=%d字",
                         rid, ("%.1fs" % first_at[0]) if first_at[0] else "-",
                         time.time() - t_gen, out_chars[0])
                # G-15 回答全文（lan-share 03）：同问诊流 C-04——测试台展示用，
                # 含官方链接尾巴与更正段，家长看到什么这里记什么（ensure_ascii
                # 同 C-04：行分隔符转义保单行）。
                LOG.info("[%s] G-15 回答全文｜%s", rid, json.dumps("".join(out_text), ensure_ascii=True))
                intent_postcheck(rid, intent, "".join(out_text), mode=answer_mode)
            except (BrokenPipeError, ConnectionResetError):
                LOG.warning("[%s] G-11 客户端断开，生成中断 | 已输出=%d字 | %.1fs",
                            rid, out_chars[0], time.time() - t_gen)
            return

        if path == "/api/report/prepare":
            # 报告盘点（ADR-0045）：direct 会话点「生成报告」的第一步——定主题、
            # 对照九板块找硬缺口、出补问（一轮 ≤ask_per_round 条、总 ≤ask_rounds 轮，
            # 由 report.py 代码硬卡）；无硬缺口（done=true）就无需补问，直接生成。
            data = self._body()
            question = (data.get("question") or "").strip()
            rid = qclog.bind(data.get("qid"), question)
            profile = data.get("profile") or read_json(PROFILE_PATH, {})
            child = with_current_grade(active_child(profile))
            agents = load_experts(cfg=cfg)
            agent_id = data.get("agent_id") or "general"
            agent = next((a for a in agents if a["id"] == agent_id), agents[-1] if agents else {})
            report_round = max(0, int(data.get("report_round") or 0))
            out = plan_report(cfg, agent, child, question, data.get("messages") or [],
                              report_round=report_round, slots=data.get("slots") or {})
            rc = report_cfg(cfg)
            LOG.info("[%s] RPT-03 报告盘点 | 主题=%s | 补问=%d 条 | 轮次=%d/%d",
                     rid, qclog.brief(out.get("topic"), 24), len(out.get("asks") or []),
                     out.get("round"), rc["ask_rounds"])
            return self._json({"ok": True, **out})

        if path == "/api/report":
            t_rep = time.time()
            data = self._body()
            question = (data.get("question") or "").strip()
            rid = qclog.bind(data.get("qid"), question)
            agent_id = data.get("agent_id") or "general"
            slots = data.get("slots") or {}
            evidence = data.get("evidence") or []
            gate = data.get("gate") or {}
            kind = data.get("kind") or "GENERAL"
            profile = data.get("profile") or read_json(PROFILE_PATH, {})
            child = with_current_grade(active_child(profile))
            agents = load_experts(cfg=cfg)
            agent = next((a for a in agents if a["id"] == agent_id), agents[-1] if agents else {})
            # 问诊官的报告（ADR-0022）：整场对话 → 剧本九板块 Markdown 详版。
            # 证据与直答版同口径：生成前按主题重检索一轮（ADR-0045 决策 6）。
            # 报告不是新问题轮（ADR-0045）：形态沿用会话已定结果，ask_round=1
            # = 题型门/来源门只拦新一轮，这里不重判、不带判型参数。
            flow, flow_note, flow_code = consult.resolve_flow(cfg, agent, data, ask_round=1)
            if flow_code:
                LOG.info("[%s] %s %s", rid, flow_code, flow_note)

            # 报告重检索（ADR-0045 决策 6）：两版报告共用——报告是正式产物，政策数字
            # 要有来源；问诊流攒的证据是按单题原问检的，跨九板块大概率盖不全。
            # 桥接降级（mock）不算真证据，回退会话证据，缺板明示兜底。
            rc = report_cfg(cfg)
            msgs_all = data.get("messages") or []

            def _append_schools(report):
                """报告固定块注入：先院校优势块，再「选科—专业—就业关联提醒」块。

                两次插入都锚在「阶段执行规划」之后——后插的排在前面，所以最终顺序是：
                阶段执行规划 → 选科与专业就业关联提醒（ADR-0086）→ 目标院校与学科优势（ADR-0079）。
                取不到/非高中就跳过对应块，绝不影响九板块正文。
                """
                md = report.get("md_body") or ""
                try:
                    body = school_section(cfg, child, msgs_all)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("[%s] RPT-06 院校板块失败：%s", rid, exc)
                    body = ""
                if body:
                    md, placed = insert_school_block(md, body)
                    LOG.info("[%s] RPT-06 院校板块 | %d 字 | %s", rid, len(body),
                             "插在阶段执行规划后" if placed else "追加在末尾")
                try:
                    chain_body = career_chain_section(cfg, child, msgs_all)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("[%s] RPT-07 关联提醒块失败：%s", rid, exc)
                    chain_body = ""
                if chain_body:
                    title = str(_career_chain_cfg(cfg).get("report_title")
                                or "选科与专业就业关联提醒").strip()
                    md, placed_chain = insert_school_block(md, chain_body, title=title)
                    LOG.info("[%s] RPT-07 选科-专业-就业关联块 | %d 字 | %s", rid,
                             len(chain_body), "插在阶段执行规划后" if placed_chain else "追加在末尾")
                report["md_body"] = md
                return report

            def _report_evidence(topic):
                ev_use, ev_note = evidence, "会话证据"
                if not (rc["retrieval"] and msgs_all):
                    return ev_use, ev_note
                t_r = time.time()
                ev_r, ev_src_r, _cov_r, _pool_r = rag_search(
                    topic, cfg, rid, top_k=rc["retrieve_k"],
                    per_doc_cap=max(1, int((cfg.get("rag") or {}).get("per_doc_cap") or 3)),
                    agent=agent["id"], pick=False)
                if ev_r and ev_src_r == "rag":
                    ev_use, ev_note = ev_r, "重检索 %d 段" % len(ev_r)
                else:
                    ev_note = "重检索降级（%s），回退会话证据" % ev_src_r
                LOG.info("[%s] RPT-04 报告重检索 | 主题=%s | %s | %.1fs",
                         rid, qclog.brief(topic, 24), ev_note, time.time() - t_r)
                return ev_use, ev_note

            # 报告主题：盘点定过的用盘点的；没盘点过的按首条主诉（问诊流）或原问题兜底
            topic = (data.get("topic") or "").strip()

            if flow == "consult" and data.get("messages"):
                msgs = msgs_all
                LOG.info("[%s] ─────── 生成报告（问诊版）| 专家=%s | 对话 %d 条 | 片段=%d 条",
                         rid, agent["name"], len(msgs), len(evidence))
                # P2（2026-11-28）报告同带首轮主诉类型：与 chat 侧同一主诉，吃同一缓存
                _fu = next((str(m.get("content") or "").strip()
                            for m in msgs
                            if isinstance(m, dict) and m.get("role") == "user"
                            and str(m.get("content") or "").strip()), "") or (question or "")
                _intent, _ = detect_intent(_fu, cfg, child, agent, want_ask=False)
                # 问诊版也重检索（与直答版同口径）：主题优先用盘点的，否则首条主诉
                ev_use, ev_note = _report_evidence(topic or _fu or question)
                report = build_report_consult(cfg, agent, child, question,
                                              msgs, ev_use, gate,
                                              kind, slots=slots, intent=_intent)
                report["disclaimer"] = DISCLAIMER_TEXT[kind]
                report["watermark"] = cfg.get("app", {}).get("watermark", "")
                report["generated_at"] = time.strftime("%Y-%m-%d %H:%M")
                LOG.info("[%s] RPT-02 问诊报告完成 | 标题=%s | 正文=%d字 | 证据=%s | %.1fs",
                         rid, qclog.brief(report.get("title"), 30),
                         len(report.get("md_body") or ""), ev_note, time.time() - t_rep)
                return self._json({"ok": True, "report": _append_schools(report)})
            # ── 直答版报告（ADR-0045）：整场会话汇总 + 按主题重检索 + 九板块缺板明示。
            # 旧 JSON 版（build_report）退役：direct 会话的报告与问诊版同为九板块，
            # 差别只在剧本（问诊官用自己的剧本，其他官用公共骨架）。
            LOG.info("[%s] ─────── 生成报告（直答版）| 专家=%s | 对话 %d 条 | 片段=%d 条",
                     rid, agent["name"], len(msgs_all), len(evidence))
            ev_use, ev_note = _report_evidence(topic or question)
            report = build_report_direct(cfg, agent, child, question,
                                         msgs_all, ev_use, gate, kind,
                                         topic=topic, slots=slots)
            report["disclaimer"] = DISCLAIMER_TEXT[kind]
            report["watermark"] = cfg.get("app", {}).get("watermark", "")
            report["generated_at"] = time.strftime("%Y-%m-%d %H:%M")
            LOG.info("[%s] RPT-05 直答报告完成 | 标题=%s | 正文=%d字 | 证据=%s | %.1fs",
                     rid, qclog.brief(report.get("title"), 30),
                     len(report.get("md_body") or ""), ev_note, time.time() - t_rep)
            return self._json({"ok": True, "report": _append_schools(report)})

        return self._json({"error": "not found"}, 404)


class LocalServer(ThreadingHTTPServer):
    """本地单实例服务。

    不能用默认的 allow_reuse_address：Windows 上 SO_REUSEADDR 允许第二个进程
    绑同一个端口而且两边都不报错，请求被系统随机分给新旧两个实例。
    表现是「改了 config 重启后行为没变」「日志分散在两个进程里」，很难查。
    关掉之后第二个实例会正常抛 OSError，走下面「已在运行」的分支。

    Linux 上反过来：每次重启时端口上常留着上一实例的 TIME_WAIT（家长页面还在连、
    浏览器 keep-alive 刚断），不开 SO_REUSEADDR 就绑不上，systemd 空转重试几十秒
    （2026-11-30 线上实测）。Linux 的 SO_REUSEADDR 不允许两个活着的监听并存，只放行
    TIME_WAIT 重绑，所以按平台开：Windows 关、其余开。
    """

    allow_reuse_address = sys.platform != "win32"
    allow_reuse_port = False
    daemon_threads = True


def _port_busy(port):
    """端口上有没有人在听。只探测连接，不绑定，避免影响 TIME_WAIT。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        s.close()


# 本次进程的身份：前端每 4 秒读 /api/ui/ping，看到 boot_id 变了就知道服务重启过，
# 于是自己原地刷新（不新开窗口）。见 _page_already_open。
BOOT_ID = uuid.uuid4().hex
# 心跳窗口：页面 4 秒一拍，但切到后台标签后浏览器会把定时器节流（可能一分钟才一拍），
# 所以窗口放到 120 秒——只要近两分钟内有页面心跳，就按「页面大概率还开着」处理。
# 宁可偶尔不弹（console 里有地址，手动开即可），也不攒重复窗口。
UI_BEAT_WINDOW = 120.0
_UI_BEAT = os.path.join(DATA, ".ui_heartbeat")
_UI_BEAT_WRITE = {"t": 0.0}


def _read_ui_beat():
    """网页最后一次来 /api/ui/ping 的时刻；文件没有/读坏了都算 0（=没有页面）。"""
    try:
        with open(_UI_BEAT, "r", encoding="utf-8") as f:
            return float(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0.0


def _touch_ui_beat():
    """页面在轮询 /api/ui/ping，这就是「有一页开着」的心跳。

    必须落文件：判断发生在重启后的新进程里，进程内的变量都丢了。
    多个标签/多页同时轮询时按 1 秒合并，免得每 4 秒都写盘。
    """
    now = time.time()
    if now - _UI_BEAT_WRITE["t"] < 1.0:
        return
    _UI_BEAT_WRITE["t"] = now
    try:
        with open(_UI_BEAT, "w", encoding="utf-8") as f:
            f.write("%.3f" % now)
    except OSError:
        pass


def _ui_alive(window=UI_BEAT_WINDOW):
    """此刻有没有页面开着：最近 window 秒内收到过页面心跳。"""
    return time.time() - _read_ui_beat() <= window


def _ui_title_parts(cfg):
    """页面的窗口标题特征：app.name + app.subtitle（如「成长罗盘」「高中选科规划助手」）。

    主页面标题是 `成长罗盘 · 高中选科规划助手`（index.html 的 <title>，applyHealth
    也会写一段同样的），管理台是 `成长罗盘 · 管理台`——因为要求两段都在，
    管理台不会误判成主页。改名只改 config.app 即可，这里不写死品牌名。
    """
    a = (cfg or {}).get("app") or {}
    parts = [str(a.get(k) or "").strip() for k in ("name", "subtitle")]
    parts = [p for p in parts if p]
    return parts or ["成长罗盘"]


def _title_matches(title, cfg):
    """窗口标题是否就是主页面：要求特征串全部出现。

    管理台标题是 `成长罗盘 · 管理台`，不含「高中选科规划助手」→ 不算主页面
    （否则重启时会把管理台窗口当成主页提上来，而那一页不会自己刷新）。
    """
    return all(p in (title or "") for p in _ui_title_parts(cfg))


def _find_ui_windows(cfg):
    """枚举桌面顶层窗口，返回 (枚举是否可用, 命中特征串的句柄列表)。

    为什么不靠页面心跳判「有没有页面开着」：心跳只能证明「近期有页面轮询过」，
    页面进程已经死掉/被浏览器挂起时，心跳还会在窗口期内残留（实测：页面 16:05:27
    停止轮询，之后三次重启都因心跳未过期而不弹窗 → 用户完全看不到界面），
    反过来老页面不打心跳又会重复开窗。窗口标题是外部事实，页面活着才存在。
    """
    if os.name != "nt":
        return False, []
    try:
        import ctypes
        from ctypes import wintypes

        u = ctypes.windll.user32
        found = []
        CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            if not u.IsWindowVisible(hwnd):
                return True
            n = u.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            if _title_matches(buf.value, cfg):
                found.append(hwnd)
            return True

        u.EnumWindows(CB(_cb), 0)
        return True, found
    except Exception:
        return False, []


def _focus_window(hwnd):
    """把已有窗口提到前台（最小化的先还原）。失败无所谓——页面自己在轮询，
    后台也能发现 boot_id 变了并刷新，不必非得在前台。"""
    try:
        import ctypes

        u = ctypes.windll.user32
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)      # SW_RESTORE
        u.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _page_already_open(cfg=None):
    """有没有页面开着。以「桌面窗口存在」为准，窗口枚举不可用时才退回心跳。

    窗口枚举可用 → 有窗口就是开着、没窗口就是关了（心跳一概不看，它会因页面
    已死而残留，把「该弹窗」误判成「已开着」，用户就看不到界面了）。
    窗口枚举不可用（非 Windows / 权限受限）→ 退回本机心跳，宁可不弹也不刷屏。
    """
    usable, wins = _find_ui_windows(cfg)
    if usable:
        return bool(wins)
    return _ui_alive()


def _open_ui(cfg, url):
    """只在「确实没有页面开着」时弹窗；页面开着就把它提到前台，不再新开。

    以前每起一次服务（含发现端口已占用）都无条件 webbrowser.open(url)，一上午重启十几次
    就攒出一排重复窗口。现在：
      0. 桌面上已有标题为「成长罗盘 · 高中选科规划助手」的窗口 → 提到前台就完事，页面自己刷新
         （窗口是外部事实：页面活着才有，页面死了就没有，不会像心跳那样残留）；
      1. 窗口枚举不可用（非 Windows）→ 退回近两分钟本机心跳，有心跳也不新开；
      2. 都没有（冷启动、首次启动、页面已关）→ 才真正打开一个；
      3. app.open_ui = false 时一律不弹（脚本/自动化里起服务用）。
    打不开页面不影响服务本身，异常全部吞掉。
    """
    app_cfg = (cfg or {}).get("app") or {}
    if app_cfg.get("open_ui") is False:
        return
    usable, wins = _find_ui_windows(cfg)
    if wins:
        _focus_window(wins[0])
        LOG.info("[UI-01] 已有页面窗口 %d 个，提到前台并交给它自己刷新，不新开：%s",
                 len(wins), url)
        return
    if not usable and _ui_alive():
        LOG.info("[UI-01] 窗口枚举不可用，但近两分钟有本机页面心跳，判为页面还开着，不新开：%s", url)
        return
    for _exe in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                 r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
        if not os.path.exists(_exe):
            continue
        try:
            # 不等待、独立进程组：关掉这个控制台不该把浏览器窗口也带走
            subprocess.Popen([_exe, "--app=" + url], close_fds=True,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            return
        except OSError:
            continue
    try:
        webbrowser.open(url)
    except Exception:
        LOG.warning("打开页面失败（不影响服务）：%s", url)


def main():
    ensure_config()
    cfg = load_config()
    port = int(cfg.get("app", {}).get("port", 8777))
    if len(sys.argv) > 1 and sys.argv[1].isdigit():
        port = int(sys.argv[1])
    # lan-share 01：host 默认只听本机；内网分享期间 config 设 0.0.0.0（所有网卡可访问）
    host = str(cfg.get("app", {}).get("host") or "127.0.0.1")
    url = "http://127.0.0.1:%d/" % port
    lan_url = None
    if host == "0.0.0.0":
        # 同事用的地址是这台机器的内网 IP：探出默认路由网卡直接印在横幅上，
        # 免得现场 ipconfig 找（connect 不发包，只为让系统选一张网卡）
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as _s:
                _s.settimeout(0.5)
                _s.connect(("10.255.255.255", 1))
                lan_url = "http://%s:%d/" % (_s.getsockname()[0], port)
        except OSError:
            lan_url = None
    server = None
    for i in range(3):
        try:
            server = LocalServer((host, port), Handler)
            break
        except OSError:
            # 端口上真有人听着 → 已经在跑了，别再起第二个。
            if _port_busy(port):
                print("端口 %d 已被占用——服务已经在运行了。" % port)
                print("直接打开：%s" % url)
                # 已经有页面窗口开着 → 绝不再开一个：把它提到前台，
                # 那一页连着的是正在跑的这个进程，本来就正常。
                if _page_already_open(cfg):
                    LOG.info("[UI-01] 服务已在运行且页面开着，不新开窗口：%s", url)
                    _wins = _find_ui_windows(cfg)[1]
                    if _wins:
                        _focus_window(_wins[0])
                else:
                    _open_ui(cfg, url)
                time.sleep(2)
                return
            # 没人听却绑不上：上一实例刚结束、端口还在回收，稍等重试。
            if i == 2:
                print("端口 %d 绑定失败，请稍后重试。" % port)
                return
            time.sleep(0.6)

    print("=" * 52)
    print("  %s · %s（本地体验版）" % ((cfg.get("app") or {}).get("name") or "成长罗盘",
                                      (cfg.get("app") or {}).get("subtitle") or "高中选科规划助手"))
    print("  地址：%s" % url)
    if lan_url:
        print("  内网：%s（发给同事测试用这个）" % lan_url)
    # open 登录（需求 7）：手机号+姓名即身份，没有任何凭证校验。
    # 这在公网/内网共享环境等于「谁都能读写别人档案」，必须每次启动都显式警告。
    if accounts.auth_mode(cfg) == "open":
        print("  登录：open 模式——只要手机号+姓名，不校验口令")
        if host not in ("127.0.0.1", "::1", "localhost"):
            print("  ⚠️  注意：host=%s 对外可访问 + 无口令 = 任何人可读写任一手机号的档案！" % host)
            print("        仅限本机试用；对外部署请把 app.auth_mode 改回 pin 并设置 share_pin")
    elif accounts.auth_mode(cfg) == "off":
        print("  登录：已关闭（本机单人模式，档案落 data/profile.json）")
    print("  模型：%s" % ("已接入 " + cfg["llm"]["model"] if llm_ready(cfg) else "未配置 → 模拟模式"))
    st = bridge_status(cfg)
    print("  RAG ：%s" % (("桥接" + st + " " + cfg["rag"]["url"]) if st else "未配置 → 模拟检索"))
    if st in ("未启动", "加载中（稍等 20—80 秒）"):
        print("        提示：双击 start_single.bat 可一并拉起知识库桥接（单终端）")
    _proxy = str((cfg.get("app") or {}).get("trusted_proxy_header") or "").strip()
    if _proxy:
        if host in ("127.0.0.1", "::1", "localhost"):
            print("  隧道：来源 IP 取自代理头 %s（ADR-0038）" % _proxy)
        else:
            print("  隧道：已配 trusted_proxy_header 但 host=%s，代理头被忽略（防伪造）" % host)
    # 思考模型没关 thinking 会先吃掉 max_tokens，正文半截或为空（ADR-0043）
    _miss = []
    for _name, _d in (("主", cfg.get("llm") or {}),
                      ("备用", (cfg.get("llm") or {}).get("fallback") or {}),
                      ("判定", (cfg.get("intent") or {}).get("llm") or {}),
                      ("挑证", (cfg.get("rag") or {}).get("pick") or {})):
        _m = str(_d.get("model") or "").lower()
        if (_d.get("enabled") and not _d.get("thinking")
                and any(k in _m for k in ("deepseek", "reasoner", "qwq", "r1"))):
            _miss.append(_name)
    if _miss:
        print("  ! 思考模型未关 thinking（%s 段）：正文可能被截断或为空，见 ADR-0043" % "/".join(_miss))
    print("  关闭窗口或按 Ctrl+C 结束")
    print("=" * 52)
    threading.Timer(1.0, lambda: _open_ui(cfg, url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
