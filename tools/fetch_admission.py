# -*- coding: utf-8 -*-
"""抓取省级考试院官方「本科普通批投档线 + 考生分数分布（一分一段）」，解析成结构化 JSON。

用途：回答「我这个分数/位次能上哪些大学」——按官方投档线表和一分一段表做比对，
不靠检索片段里的数字（数字进散文必被模型改写，必须走结构化查询）。

用法：
    python fetch_admission.py --province beijing --year 2026            # 默认 2026 + 2025
    python fetch_admission.py --province beijing --year 2026 --force    # 忽略本地缓存重下
    python fetch_admission.py --check                                   # 只校验已落地的 JSON

产出：data/admission/<province>/<year>.json

口径（写进 JSON 的 _doc 与 sources，回答必须照抄）：
- 投档线是「院校专业组最低投档总分」，不是录取承诺；同分再看语文/数学/外语单科；
- 一分一段是「本段人数 / 累计人数」，累计人数即该分数的全市位次上限；
- 投档线每年变动，跨年只能看趋势，不能直接套用。

礼貌抓取：只取官方公告页与附件 PDF，UA 标明用途，请求间隔 1.2 秒，不并发。
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

# 2026-12-15 仓库重构把本脚本移进 tools/：根目录要上跳一层，否则数据写到 tools/data/
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_ROOT = os.path.join(HERE, "data", "admission")
CACHE_ROOT = os.path.join(HERE, ".qc_tmp", "admission")
UA = {"User-Agent": "Mozilla/5.0 (compatible; QichengBot/1.0; education planning research)"}

# 官方公告页（页面内再取附件 PDF 链接）：province → year → {toudang, fenduan}
PAGES = {
    "beijing": {
        2026: {
            "toudang": "https://www.bjeea.cn/html/gkgz/tzgg/2026/0720/88283.html",
            "fenduan": "https://www.bjeea.cn/html/gkgz/tzgg/2026/0624/88238.html",
        },
        2025: {
            "toudang": "https://www.bjeea.cn/html/gkgz/tzgg/2025/0720/87252.html",
            "fenduan": "https://www.bjeea.cn/html/gkgz/tzgg/2025/0625/87165.html",
        },
    },
    # 上海考试院直接把 PDF 挂在 CDN 上（没有可解析的公告页 /uploads 结构）。
    # 2025 的一分一段是**纯图片 PDF**（8MB、无文字层），不落地；2026 的表格是文本层。
    "shanghai": {
        2026: {
            "toudang": "https://cdn.shmeea.edu.cn/resource/upload/www/20260706/53767.pdf",
            "fenduan": "https://www.shmeea.edu.cn/download/20260623/2/0.pdf",
        },
    },
    # 江苏：物理/历史两套投档线与逐分段表（3+1+2，首选科目决定用哪张表）。
    # 逐分段只有 JPG（官方页面就是 jpg），用 OCR 还原；需要 rapidocr-onnxruntime。
    # 浙江：普通类第一段是「专业平行志愿」（一行一个专业，带官方位次），没有专业组。
    # 投档线是 .xls（需要 xlrd），成绩分数段表是文本 PDF；表里不含选科要求。
    # 山东：普通类常规批第 1 次志愿（专业/类平行志愿，3+3）。
    # 投档表只有「最低位次」没有分数 → 分数按当年一分一段表由位次反查（doc.score_from_rank）。
    # 选考科目要求写「物理、化学」（都要），没有专业组。
    "shandong": {
        2026: {
            "toudang": "https://www.sdzk.cn/Floadup/file/20260719/6392007688153010366643145.xls",
            "fenduan": "https://www.sdzk.cn/Floadup/file/20260625/6391799529165570082629463.xls",
        },
    },
    "zhejiang": {
        2026: {
            "toudang": "https://www.zjzs.net/module/download/downfile.jsp?classid=0&showname=%E6%B5%99%E6%B1%9F%E7%9C%812026%E5%B9%B4%E6%99%AE%E9%80%9A%E9%AB%98%E6%A0%A1%E6%8B%9B%E7%94%9F%E6%99%AE%E9%80%9A%E7%B1%BB%E7%AC%AC%E4%B8%80%E6%AE%B5%E5%B9%B3%E8%A1%8C%E6%8A%95%E6%A1%A3%E5%88%86%E6%95%B0%E7%BA%BF%E8%A1%A8.xls&filename=22238acf41fe4b17b534e4c1f258846d.xls",
            "fenduan": "https://www.zjzs.net/module/download/downfile.jsp?classid=0&showname=%E6%B5%99%E6%B1%9F%E7%9C%812026%E5%B9%B4%E6%99%AE%E9%80%9A%E9%AB%98%E6%A0%A1%E6%8B%9B%E7%94%9F%E6%88%90%E7%BB%A9%E5%88%86%E6%95%B0%E6%AE%B5%E8%A1%A8(%E6%80%BB%E5%88%86).pdf&filename=2af4db3ba885492fa7a607469eb75800.pdf",
        },
    },
    "jiangsu": {
        2026: {
            "tracks": {
                "物理": {
                    "toudang": "https://www.jseea.cn/webfile/upload/2026/07-18/08-56-020181325224619.pdf",
                    "fenduan": "https://www.jseea.cn/webfile/upload/2026/06-24/18-24-3208191910823240.jpg",
                },
                "历史": {
                    "toudang": "https://www.jseea.cn/webfile/upload/2026/07-18/08-52-580440-91101239.pdf",
                    "fenduan": "https://www.jseea.cn/webfile/upload/2026/06-24/18-24-3205871556923388.jpg",
                },
            },
        },
    },
}
PROVINCE_NAME = {"beijing": "北京", "shanghai": "上海", "jiangsu": "江苏", "zhejiang": "浙江",
                 "shandong": "山东"}
# 各省总分（校验分数上界、表头口径用）
SCORE_MAX = {"beijing": 750, "shanghai": 660}


def _open(url, timeout=120):
    req = urllib.request.Request(url, headers=UA)
    # 系统代理会劫持直连；考试院是内网可直连的国内站点
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return op.open(req, timeout=timeout)


def _fetch(url, timeout=120):
    with _open(url, timeout) as r:
        return r.read()


def _pdf_links(page_url):
    """公告页 → [(PDF 绝对链接, 链接文字 + title)]。

    文件名不一定是中文（2025 的附件叫「178-250H0201058.pdf」），所以按**链接文字**
    认附件，文件名只作兜底。
    """
    html = _fetch(page_url, 60).decode("utf-8", "ignore")
    out, seen = [], set()
    for m in re.finditer(r'<a\s+([^>]*?)href="([^"]*?uploads/soft/[^"]+?\.pdf)"([^>]*)>(.*?)</a>',
                         html, re.I | re.S):
        href = m.group(2)
        if href.startswith("/"):
            href = "https://www.bjeea.cn" + href
        href = urllib.parse.quote(href, safe=":/?=&%")
        if href in seen:
            continue
        seen.add(href)
        title = re.search(r'title="([^"]+)"', m.group(1) + m.group(3))
        text = re.sub(r"<[^>]+>", "", m.group(4))
        out.append((href, " ".join(x.strip() for x in (text, title.group(1) if title else "")
                                   if x.strip())))
    return html, out


def _pick_pdf(links, must, avoid=()):
    """按链接文字（其次文件名）挑附件。"""
    for want_name in (True, False):
        for u, text in links:
            hay = text if want_name else urllib.parse.unquote(u)
            if all(k in hay for k in must) and not any(k in hay for k in avoid):
                return u
    return ""


def _download(url, name, force=False):
    os.makedirs(CACHE_ROOT, exist_ok=True)
    path = os.path.join(CACHE_ROOT, name)
    if os.path.exists(path) and not force:
        data = open(path, "rb").read()
        return path, data
    data = _fetch(url)
    open(path, "wb").write(data)
    time.sleep(1.2)
    return path, data


# ── 解析：投档线 ──────────────────────────────────────────────────────────
_ROW_SCHOOL = re.compile(r"(\d{4})\s+(.+)")
_ROW_GROUP = re.compile(r"(\d{2})\s+(.+)")


def parse_toudang(pdf_path):
    """投档线 PDF → [{seq, school_code, school, group, require, score, cn, math, en,
    elective, other?}]。按「序号 → 院校行 → 专业组行 → 总分 → 四科明细」状态机走。

    行边界靠「序号行的下一行是 4 位院校代号+校名」判定：没有四科明细的行，
    紧跟的就是下一行的序号，不能把序号当成分数吞掉。
    """
    import fitz  # 只在桥接 venv（rag/kotaemon）里跑本脚本

    doc = fitz.open(pdf_path)
    lines = [ln.strip() for page in doc for ln in page.get_text("text").splitlines() if ln.strip()]
    n = len(lines)

    def starts_row(k):
        # 序号 1..1597（2026 已过千）：4 位序号行本身独立，下一行才是「4 位院校代号+校名」
        return (k + 1 < n and re.fullmatch(r"\d{1,4}", lines[k] or "")
                and re.fullmatch(r"\d{4}\s+\S.*", lines[k + 1] or ""))

    rows, bad, i = [], [], 0
    while i < n:
        if not (starts_row(i) and i + 2 < n):
            i += 1
            continue
        m1 = _ROW_SCHOOL.fullmatch(lines[i + 1])
        if not m1:
            bad.append((lines[i], lines[i + 1]))
            i += 1
            continue
        name = m1.group(2).strip()
        k = i + 2
        # 校名会折行（「北京信息科技大学(张家」/「口校区)」）：专业组行之前都是校名
        while k < n and not re.fullmatch(r"\d{2}\s+\S.*", lines[k] or "") and not starts_row(k):
            name += lines[k]
            k += 1
        m2 = _ROW_GROUP.fullmatch(lines[k]) if k < n else None
        if not m2:
            bad.append((lines[i], "no-group"))
            i += 1
            continue
        row = {"seq": int(lines[i]), "school_code": m1.group(1), "school": name.replace(" ", ""),
               "group": m2.group(1), "require": m2.group(2).strip()}
        j = k + 1
        # 选科要求也会折行（「物理＋化学＋生物(中外」/「合办)」），最多接 2 行
        for _ in range(2):
            if (j < n and not re.fullmatch(r"\d{3}", lines[j] or "") and not starts_row(j)
                    and not re.match(r"^(语文|数学|外语)线[:：]", lines[j] or "")):
                row["require"] += lines[j].strip()
                j += 1
            else:
                break
        if j >= n or not re.fullmatch(r"\d{3}", lines[j] or ""):
            bad.append((row["seq"], "no-score"))
            i += 1
            continue
        row["score"] = int(lines[j])
        j += 1
        if j < n and not starts_row(j):
            nums = []
            while (j < n and len(nums) < 4 and not starts_row(j)
                   and re.fullmatch(r"\d{2,3}", lines[j] or "")):
                nums.append(int(lines[j]))
                j += 1
            if len(nums) == 4:
                row.update(cn=nums[0], math=nums[1], en=nums[2], elective=nums[3])
            elif nums:
                bad.append((row["seq"], "part-nums"))
        if j < n and re.match(r"^(语文|数学|外语)线[:：]", lines[j] or ""):
            row["other"] = lines[j]
            j += 1
        rows.append(row)
        i = j
    seqs = [r["seq"] for r in rows]
    missing = sorted(set(range(1, (max(seqs) if seqs else 0) + 1)) - set(seqs))
    return rows, bad, missing


# ── 解析：上海投档线（表格无文字状态机，逐单元格成行）─────────────────────
_SH_CODE = re.compile(r"^(\d{3}(?:\d{2}|Q\d))$")
_SH_NAME = re.compile(r"^(.+?)\((\d{2}|Q\d)\)$")
_SH_GTE = re.compile(r"^(\d{3})分及以上$")


def parse_toudang_sh(pdf_path, gte_line=580):
    """上海投档线 PDF → 组行。表格没有选科要求列，选科一律「未知」（需核对）。

    版式：院校专业组代码 / 院校专业组名称 / 投档线 / 末位投档考生对应成绩 7 项。
    580 分以上只写「580分及以上」（逐人告知）→ score 记为 580、gte=True，选档时
    只按「冲」保守处理（见 admission.pick）。
    """
    import fitz

    doc = fitz.open(pdf_path)
    lines = [ln.strip() for page in doc for ln in page.get_text("text").splitlines() if ln.strip()]
    n = len(lines)
    rows, bad, i = [], [], 0
    while i < n:
        if not (_SH_CODE.fullmatch(lines[i]) and i + 1 < n and _SH_NAME.fullmatch(lines[i + 1])):
            i += 1
            continue
        code, name = lines[i], lines[i + 1]
        m = _SH_NAME.fullmatch(name)
        group = m.group(2)
        if code[3:] != group:  # 代码后两位 = 专业组号
            bad.append((code, name, "code-group-mismatch"))
            i += 1
            continue
        j = i + 2
        score, gte = None, False
        mg = _SH_GTE.fullmatch(lines[j]) if j < n else None
        if mg:
            score, gte = int(mg.group(1)), True
            j += 1
        elif j < n and re.fullmatch(r"\d{3}", lines[j]):
            score = int(lines[j])
            j += 1
        detail = []
        while j < n and len(detail) < 7 and re.fullmatch(r"\d{1,3}", lines[j]) \
                and not _SH_CODE.fullmatch(lines[j]):
            detail.append(int(lines[j]))
            j += 1
        if score is None:
            bad.append((code, name, "no-score"))
            i = j if j > i else i + 1
            continue
        if gte and detail:
            bad.append((code, name, "gte-with-detail"))
        row = {"seq": len(rows) + 1, "school_code": code[:3], "school": m.group(1),
               "group": group, "require": "", "score": score, "gte": gte}
        if len(detail) == 7:
            row.update(cn_math=detail[0], cn_or_math=detail[1], en=detail[2],
                       elective=detail[3:6], bonus=detail[6])
        rows.append(row)
        i = j
    return rows, bad, []


# ── 解析：山东投档线（XLS，一行一个专业；只有最低位次）──────────────
def parse_toudang_sd(path):
    """山东普通类常规批第 1 次志愿投档表 XLS → 专业行（无分数，分数事后按位次反查）。"""
    import xlrd

    sh = xlrd.open_workbook(path).sheet_by_index(0)
    rows, bad = [], []
    for r in range(2, sh.nrows):
        vals = [sh.cell_value(r, c) for c in range(sh.ncols)]
        major_cell = str(vals[0]).strip()
        school_cell = str(vals[1]).strip()
        req = str(vals[2]).strip()
        raw = str(vals[3]).strip()
        if not major_cell and not school_cell:
            continue
        m = re.match(r"([A-Z]\d{3})(.+)$", school_cell)
        if not m:
            bad.append((school_cell, "school-code"))
            continue
        scode, sname = m.groups()
        # 专业代号是 1–3 位字母数字（17 / A / F1 / Q8），后面跟空格再接专业名
        mm = re.match(r"([0-9A-Za-z]{1,3})\s+(.+)$", major_cell)
        mcode, mname = (mm.group(1), mm.group(2)) if mm else ("", major_cell)
        note = ""
        if raw.startswith("前"):
            k = re.search(r"\d+", raw)
            if not k:
                bad.append((major_cell, "bad-rank"))
                continue
            rank = int(k.group())
            note = raw
        else:
            try:
                rank = int(float(raw))
            except (TypeError, ValueError):
                bad.append((major_cell, "bad-rank"))
                continue
        row = {"seq": len(rows) + 1, "school_code": scode, "school": sname,
               "group": mcode, "major": mname, "require": req, "rank_pub": rank}
        if note:
            row["rank_note"] = note
        rows.append(row)
    return rows, bad, []


# ── 解析：山东一分一段（XLS，15 列=分数段 + 7 科×(本段,累计)；取「全体」）──
def parse_fenduan_sd(path):
    import xlrd

    sh = xlrd.open_workbook(path).sheet_by_index(0)
    out = []
    for r in range(3, sh.nrows):
        try:
            score = int(float(sh.cell_value(r, 0)))
            cnt = int(float(sh.cell_value(r, 1)))
            cum = int(float(sh.cell_value(r, 2)))
        except (TypeError, ValueError):
            continue
        out.append({"score": score, "gt": False, "count": cnt, "cum": cum})
    return out


def score_for_rank(rank_rows, rank):
    """位次 → 分数：表按分数降序，取第一个累计人数 ≥ 该位次的分数（山东只有位次）。"""
    if not rank_rows or not rank:
        return None
    for row in rank_rows:
        if row["cum"] >= rank:
            return row["score"]
    return rank_rows[-1]["score"]


# ── 解析：浙江投档线（XLS，一行一个专业；官方给位次）────────────────────
def parse_toudang_zj(path):
    """浙江普通类第一段平行投档线 XLS → 专业行。

    表头：学校代号/学校名称/专业代号/专业名称/计划数/分数线/位次。
    没有选科要求列、没有专业组（浙江是专业平行志愿）→ require 留空、整表需核对选科。
    """
    import xlrd

    book = xlrd.open_workbook(path)
    sh = book.sheet_by_index(0)
    head = [str(sh.cell_value(0, c)).strip() for c in range(sh.ncols)]
    want = ["学校代号", "学校名称", "专业代号", "专业名称", "分数线", "位次"]
    if not all(w in head for w in want):
        raise SystemExit("浙江投档线表头不符：%s" % head)
    idx = {w: head.index(w) for w in want}
    rows, bad = [], []
    for r in range(1, sh.nrows):
        vals = [sh.cell_value(r, c) for c in range(sh.ncols)]
        code = str(vals[idx["学校代号"]]).strip()
        if not code:
            continue
        try:
            score = int(float(vals[idx["分数线"]]))
        except (TypeError, ValueError):
            bad.append((code, "no-score"))
            continue
        raw_rank = vals[idx["位次"]]
        try:
            rank = int(float(raw_rank)) if str(raw_rank).strip() else None
        except (TypeError, ValueError):
            rank = None
        row = {"seq": len(rows) + 1,
               "school_code": code,
               "school": str(vals[idx["学校名称"]]).strip(),
               "group": str(vals[idx["专业代号"]]).strip(),
               "major": str(vals[idx["专业名称"]]).strip(),
               "require": "",
               "score": score}
        # 官方位次（浙江投档线自带）；一段线压线未招满的行为空 → 查询时按分数折位次
        if rank is not None:
            row["rank_pub"] = rank
        rows.append(row)
    return rows, bad, []


# ── 解析：浙江成绩分数段表（总分，逐分；首行「693↑」）────────────────
def parse_fenduan_zj(pdf_path):
    import fitz

    doc = fitz.open(pdf_path)
    lines = [ln.strip() for ln in "\n".join(pg.get_text("text") for pg in doc).splitlines()
             if ln.strip()]
    out, i = [], 0
    while i < len(lines):
        m = re.fullmatch(r"(\d{3})(?:↑|分及以上)", lines[i])
        if m:
            # 首行有两种版式：北京/上海印两列（人数、累计），浙江只印一个数（两者相同）
            top = int(m.group(1))
            if i + 1 < len(lines) and lines[i + 1].isdigit():
                n = int(lines[i + 1])
                nxt = int(lines[i + 2]) if i + 2 < len(lines) and lines[i + 2].isdigit() else None
                if nxt == n:                       # 两列且相同
                    out.append({"score": top, "gt": True, "count": n, "cum": n})
                    i += 3
                    continue
                if nxt is None or nxt <= top - 1:  # 单列；下一行是下一分数
                    out.append({"score": top, "gt": True, "count": n, "cum": n})
                    i += 2
                    continue
                # 两列不同（理论上首行不会）→ 两列都取
                if nxt is not None:
                    out.append({"score": top, "gt": True, "count": n, "cum": nxt})
                    i += 3
                    continue
        elif re.fullmatch(r"\d{3}", lines[i]) and i + 2 < len(lines):
            a, b, c = lines[i], lines[i + 1], lines[i + 2]
            if a.isdigit() and b.isdigit() and c.isdigit():
                out.append({"score": int(a), "gt": False, "count": int(b), "cum": int(c)})
                i += 3
                continue
        i += 1
    return out


# ── 解析：江苏投档线（一行一组，分数与同分项分行；括号尾巴会折行）──────────
_JS_ROW = re.compile(r"^(\d{4})\s+(.+?)(\d{2})专业组(\(.*)$")


def _paren_balance(t):
    return t.count("(") - t.count(")")


def parse_toudang_js(pdf_path):
    """江苏投档线 PDF → 组行。选科要求是「再选科目」（不含首选，首选由科类表决定）。"""
    import fitz

    doc = fitz.open(pdf_path)
    lines = [ln.strip() for ln in "\n".join(pg.get_text("text") for pg in doc).splitlines()
             if ln.strip()]
    n = len(lines)
    rows, bad, i = [], [], 0
    while i < n:
        m = _JS_ROW.match(lines[i])
        if not m:
            i += 1
            continue
        code, name, group, tail = m.groups()
        # 长尾巴（「…联合培养项」+「目)」）折行：补齐括号
        while _paren_balance(tail) > 0 and i + 1 < n and not _JS_ROW.match(lines[i + 1]) \
                and not re.fullmatch(r"\d{1,3}", lines[i + 1]):
            i += 1
            tail += lines[i]
        parts = re.findall(r"\(([^()]*)\)", tail)
        if not parts:
            bad.append((code, name, "no-require"))
            i += 1
            continue
        req, note = parts[0].strip(), " ".join(p.strip() for p in parts[1:])
        j = i + 1
        nums = []
        while j < n and len(nums) < 7 and re.fullmatch(r"\d{1,3}", lines[j]) \
                and not _JS_ROW.match(lines[j]):
            nums.append(int(lines[j]))
            j += 1
        if not nums:
            bad.append((code, name, "no-score"))
            i = max(j, i + 1)
            continue
        row = {"seq": len(rows) + 1, "school_code": code, "school": name.replace(" ", ""),
               "group": group, "require": req, "score": nums[0]}
        if note:
            row["note"] = note
        if len(nums) >= 7:
            row.update(cn_math=nums[1], cn_max=nums[2], en=nums[3],
                       first_subj=nums[4], elective_max=nums[5], volunteer=nums[6])
        elif len(nums) > 1:
            bad.append((code, name, "part-nums"))
        rows.append(row)
        i = j
    return rows, bad, []


# ── 解析：一分一段 ────────────────────────────────────────────────────────
def parse_fenduan(pdf_path):
    """分数分布 PDF → [{score, gt, count, cum}]；首行「NNN分以上」记 gt=True。"""
    import fitz

    doc = fitz.open(pdf_path)
    lines = [ln.strip() for page in doc for ln in page.get_text("text").splitlines() if ln.strip()]
    out, i = [], 0
    while i < len(lines):
        m = re.fullmatch(r"(\d{3})分及?以上", lines[i])
        if m and i + 2 < len(lines) and lines[i + 1].isdigit() and lines[i + 2].isdigit():
            out.append({"score": int(m.group(1)), "gt": True,
                        "count": int(lines[i + 1]), "cum": int(lines[i + 2])})
            i += 3
            continue
        if re.fullmatch(r"\d{3}", lines[i] or "") and i + 2 < len(lines):
            a, b, c = lines[i], lines[i + 1].rstrip(","), lines[i + 2].rstrip(",")
            if a.isdigit() and b.isdigit() and c.isdigit():
                out.append({"score": int(a), "gt": False, "count": int(b), "cum": int(c)})
                i += 3
                continue
        i += 1
    return out


# 江苏逐分段只有图片：按 9 个固定列（3 组 × 分数/同分/累计）OCR 后重建。
# 分数列可能被阴影/反色读错（实测 1 行），所以分数按「689 起逐分递减」重建，
# 累计人数做递增校验，同分人数用相邻累计差重算（OCR 读错的 8 行也随之修正）。
_JS_COLS = ((149, 290, 424), (668, 802, 935), (1176, 1311, 1443))


def parse_fenduan_js(img_path):
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        raise SystemExit("江苏逐分段表是图片，需要 OCR：pip install rapidocr-onnxruntime"
                         "（装在 rag/kotaemon/.venv 里跑）")
    res, _ = RapidOCR()(img_path)
    pts = []
    for box, text, _score in (res or []):
        t = (text or "").strip().replace(" ", "")
        m = re.fullmatch(r"(\d{3})(?:及以上|分及以上)?", t)
        if not m:
            if not re.fullmatch(r"\d{1,6}", t):
                continue
            val, gte = int(t), False
        else:
            val, gte = int(m.group(1)), t.endswith("及以上")
        x = sum(p[0] for p in box) / 4
        y = sum(p[1] for p in box) / 4
        best = (99, None, None)
        for gi, cols in enumerate(_JS_COLS):
            for ri, c in enumerate(cols):
                d = abs(x - c)
                if d < best[0]:
                    best = (d, gi, ri)
        if best[0] < 60:
            pts.append((best[1], best[2], y, val, gte))

    triples, gt_scores = [], []
    for gi in range(3):
        group = sorted((p for p in pts if p[0] == gi), key=lambda p: p[2])
        lines = []
        for p in group:
            if lines and abs(p[2] - lines[-1][0][2]) <= 20:
                lines[-1].append(p)
            else:
                lines.append([p])
        for ln in lines:
            if len(ln) != 3:
                continue
            roles = {ri: (v, gte) for _, ri, _, v, gte in ln}
            if set(roles) != {0, 1, 2}:
                continue
            triples.append((roles[0][0], roles[1][0], roles[2][0]))
            if roles[0][1]:
                gt_scores.append(roles[0][0])
    if not triples:
        return []
    uniq = {}
    for s, cnt, cum in triples:
        uniq.setdefault(cum, (s, cnt, cum))
    seq = [uniq[c] for c in sorted(uniq)]
    start = gt_scores[0] if gt_scores else seq[0][0]
    # 从「N分及以上」行开始，按累计人数递增重建
    idx0 = next((k for k, (s, cnt, cum) in enumerate(seq) if cum == cnt and s == start), 0)
    seq = seq[idx0:]
    out, prev = [], None
    for s, cnt, cum in seq:
        if prev is not None and cum <= prev:
            continue
        n = cum - prev if prev is not None else cnt
        if n <= 0 or n > 5000:
            continue
        out.append({"score": start - len(out), "gt": not out, "count": n, "cum": cum})
        prev = cum
    return out


def _validate(groups, rank, province="beijing"):
    problems = []
    top = SCORE_MAX.get(province, 750)
    if not groups:
        problems.append("投档线为空")
    else:
        seqs = [r["seq"] for r in groups]
        if sorted(seqs) != list(range(1, max(seqs) + 1)):
            problems.append("序号不连续 1..%d（有 %d 条）" % (max(seqs), len(seqs)))
        bad_score = [r for r in groups if not (200 <= (r.get("score") or 0) <= top)]
        if bad_score:
            problems.append("分数越界 %d 条" % len(bad_score))
        if any(r.get("score") is None for r in groups):
            problems.append("有行没有投档分")
        dup = len({(r["school_code"], r["group"]) for r in groups})
        if dup != len(groups):
            problems.append("院校专业组重复：%d/%d" % (dup, len(groups)))
    if not rank:
        problems.append("一分一段为空")
    else:
        cums = [r["cum"] for r in rank]
        if cums != sorted(cums):
            problems.append("累计人数非单调")
        if rank[0].get("gt") and rank[0]["count"] != rank[0]["cum"]:
            problems.append("首行「分以上」本段人数≠累计人数")
    return problems


def _source_pdf(conf, key, must, avoid, label):
    """配置给的是公告页就按链接文字挑附件；给的是 PDF 直链就直接用。"""
    url = conf[key]
    low = url.lower()
    if low.endswith((".pdf", ".xls", ".xlsx")) or "downfile.jsp" in low:
        return url
    html, links = _pdf_links(url)
    if label == "投档线" and "本科普通批" not in html:
        raise SystemExit("%s 公告页里没有「本科普通批」字样，页面可能改版" % label)
    got = _pick_pdf(links, must, avoid)
    if not got:
        raise SystemExit("%s 附件没找到" % label)
    return got


PARSE = {"beijing": (parse_toudang, parse_fenduan),
         "shanghai": (parse_toudang_sh, parse_fenduan),
         "zhejiang": (parse_toudang_zj, parse_fenduan_zj),
         "shandong": (parse_toudang_sd, parse_fenduan_sd)}


def _write_doc(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(doc, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def _fetch_tracks(province, year, conf, force):
    """多科类省份（江苏）：每个科类一套投档线 + 逐分段，存进 doc["tracks"]。"""
    tracks, problems, sources = {}, [], {}
    for name, tc in conf["tracks"].items():
        url_t, url_f = tc["toudang"], tc["fenduan"]
        path_t, data_t = _download(url_t, "%s_%d_%s_toudang.pdf" % (province, year, name), force)
        path_f, data_f = _download(url_f, "%s_%d_%s_fenduan.jpg" % (province, year, name), force)
        groups, bad, missing = parse_toudang_js(path_t)
        rank = parse_fenduan_js(path_f)
        pr = _validate(groups, rank, province)
        problems.extend("%s：%s" % (name, p) for p in pr)
        tracks[name] = {
            "preferred": name,
            "subjects_included": True,
            "rank_scope": "符合第一阶段志愿填报条件的%s等科目类考生" % name,
            "groups": groups,
            "score_rank": rank,
            "stats": {"groups": len(groups), "schools": len({r["school_code"] for r in groups}),
                      "score_rows": len(rank), "score_min": min(r["score"] for r in groups),
                      "score_max": max(r["score"] for r in groups),
                      "rank_floor": rank[-1]["score"] if rank else None,
                      "rank_total": rank[-1]["cum"] if rank else None,
                      "bad_lines": len(bad), "missing_seq": missing[:20]},
        }
        sources[name] = {
            "toudang": {"page": "", "pdf": url_t, "md5": hashlib.md5(data_t).hexdigest(),
                        "bytes": len(data_t)},
            "fenduan": {"page": "", "pdf": url_f, "md5": hashlib.md5(data_f).hexdigest(),
                        "bytes": len(data_f)},
        }
        print("  %s：专业组 %d | 院校 %d | 逐分段 %d 行（%d→%d，累计 %d）| 坏行 %d"
              % (name, len(groups), tracks[name]["stats"]["schools"], len(rank),
                 tracks[name]["stats"]["rank_floor"], tracks[name]["stats"]["score_max"],
                 tracks[name]["stats"]["rank_total"] or 0, len(bad)))
    out_path = os.path.join(OUT_ROOT, province, "%d.json" % year)
    doc = {
        "_doc": "省级考试院官方「本科普通批投档线 + 考生分数分布（逐分段统计表）」解析结果。"
                "投档线=院校专业组最低投档总分（同分再比语数/外语/首选/再选），不是录取承诺；"
                "逐分段 cum 为该科类该分数的累计位次上限。江苏按首选科目分物理/历史两套表，"
                "查询时按考生首选科目选表，没识别到首选时默认 physical 并明示。"
                "跨年只能看趋势，不能直接套用。",
        "province": PROVINCE_NAME.get(province, province),
        "year": year,
        "batch": "本科普通批",
        "score_max": SCORE_MAX.get(province, 750),
        "default_track": "物理",
        "tracks": tracks,
        "fetched": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "sources": sources,
        "parser": {"name": "fetch_admission.py", "version": 3},
    }
    _write_doc(out_path, doc)
    print("%s %d 完成（%s）" % (PROVINCE_NAME.get(province, province), year, "、".join(tracks)))
    if problems:
        print("  ⚠️ 校验问题:", "；".join(problems))
    return problems


def fetch_year(province, year, force=False):
    conf = PAGES[province][year]
    if "tracks" in conf:
        return _fetch_tracks(province, year, conf, force)
    url_t = _source_pdf(conf, "toudang", ("本科普通批", "投档线"), (), "投档线")
    if province == "beijing":
        url_f = _source_pdf(conf, "fenduan", ("考生分数分布",), ("单考",), "分数分布")
    else:
        url_f = _source_pdf(conf, "fenduan", (), (), "分数分布")

    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url_t).query)
    ext_t = os.path.splitext((qs.get("filename") or [""])[0])[1].lower() or \
        os.path.splitext(urllib.parse.urlparse(url_t).path)[1].lower() or ".pdf"
    if ext_t not in (".pdf", ".xls", ".xlsx"):
        ext_t = ".pdf"
    path_t, data_t = _download(url_t, "%s_%d_toudang%s" % (province, year, ext_t), force)
    path_f, data_f = _download(url_f, "%s_%d_fenduan.pdf" % (province, year), force)
    parse_t, parse_f = PARSE[province]
    groups, bad, missing = parse_t(path_t)
    rank = parse_f(path_f)
    score_from_rank = province == "shandong"
    if score_from_rank:
        for g in groups:
            g["score"] = score_for_rank(rank, g.get("rank_pub"))
    problems = _validate(groups, rank, province)

    out_path = os.path.join(OUT_ROOT, province, "%d.json" % year)
    rank_scope = {"shanghai": "本科录取控制分数线上考生",
                  "zhejiang": "全部普通类考生",
                  "shandong": "全体考生（夏季高考普通类）"}.get(province, "全部考生")
    batch = {"zhejiang": "普通类第一段",
             "shandong": "普通类常规批第1次志愿"}.get(province, "本科普通批")
    score_from_rank = province == "shandong"
    if score_from_rank:
        for g in groups:
            g["score"] = score_for_rank(rank, g.get("rank_pub"))
    doc = {
        "_doc": "省级考试院官方「本科普通批投档线 + 考生分数分布（一分一段）」解析结果。"
                "投档线=院校专业组最低投档总分（同分再比语文/数学/外语单科），不是录取承诺；"
                "一分一段的 cum 为该分数的累计位次上限（上海为%s）。跨年只能看趋势，不能直接套用。"
                % rank_scope,
        "province": PROVINCE_NAME.get(province, province),
        "year": year,
        "batch": batch,
        "score_max": SCORE_MAX.get(province, 750),
        "subjects_included": province not in ("shanghai", "zhejiang"),
        "score_from_rank": score_from_rank,
        "rank_scope": rank_scope,
        "fetched": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "sources": {
            "toudang": {"page": "" if ("downfile.jsp" in conf["toudang"].lower()
                                       or conf["toudang"].lower().endswith((".pdf", ".xls", ".xlsx")))
                               else conf["toudang"],
                        "pdf": url_t, "md5": hashlib.md5(data_t).hexdigest(), "bytes": len(data_t)},
            "fenduan": {"page": "" if ("downfile.jsp" in conf["fenduan"].lower()
                                       or conf["fenduan"].lower().endswith((".pdf", ".xls", ".xlsx")))
                               else conf["fenduan"],
                        "pdf": url_f, "md5": hashlib.md5(data_f).hexdigest(), "bytes": len(data_f)},
        },
        "parser": {"name": "fetch_admission.py", "version": 2 if province == "shanghai" else 1},
        "stats": {"groups": len(groups), "schools": len({r["school_code"] for r in groups}),
                  "gte_groups": sum(1 for r in groups if r.get("gte")),
                  "score_rows": len(rank),
                  "score_min": min((r["score"] for r in groups), default=None),
                  "score_max": max((r["score"] for r in groups), default=None),
                  "bad_lines": len(bad), "missing_seq": missing[:20]},
        "groups": groups,
        "score_rank": rank,
    }
    _write_doc(out_path, doc)
    print("%s %d 完成 | 专业组 %d | 院校 %d | 一分一段 %d 行 | 坏行 %d | 缺序号 %d"
          % (PROVINCE_NAME.get(province, province), year, len(groups),
             doc["stats"]["schools"], len(rank), len(bad), len(missing)))
    if problems:
        print("  ⚠️ 校验问题:", "；".join(problems))
    return problems


def check_all():
    root = OUT_ROOT
    problems = []
    for dirpath, _dirs, files in os.walk(root):
        for fn in sorted(files):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(dirpath, fn)
            doc = json.load(open(path, encoding="utf-8"))
            prov = doc.get("province")
            slug = {"北京": "beijing", "上海": "shanghai", "江苏": "jiangsu"}.get(prov, "beijing")
            if doc.get("tracks"):
                for name, tr in doc["tracks"].items():
                    pr = _validate(tr.get("groups") or [], tr.get("score_rank") or [], slug)
                    print("%s [%s] | 专业组 %d | 逐分段 %d | %s" % (
                        os.path.relpath(path, HERE), name, len(tr.get("groups") or []),
                        len(tr.get("score_rank") or []), "✅" if not pr else "❌ " + "；".join(pr)))
                    problems.extend(pr)
                continue
            pr = _validate(doc.get("groups") or [], doc.get("score_rank") or [], slug)
            print("%s | 专业组 %d | 一分一段 %d | %s" % (
                os.path.relpath(path, HERE), len(doc.get("groups") or []),
                len(doc.get("score_rank") or []), "✅" if not pr else "❌ " + "；".join(pr)))
            problems.extend(pr)
    return problems


def main():
    ap = argparse.ArgumentParser(description="抓取考试院投档线与一分一段")
    ap.add_argument("--province", default="beijing", choices=sorted(PAGES))
    ap.add_argument("--year", type=int, action="append", help="可重复；缺省取该省全部年份")
    ap.add_argument("--force", action="store_true", help="忽略本地 PDF 缓存")
    ap.add_argument("--check", action="store_true", help="只校验已落地 JSON")
    args = ap.parse_args()
    if args.check:
        pr = check_all()
        sys.exit(1 if pr else 0)
    years = args.year or sorted(PAGES[args.province], reverse=True)
    bad = 0
    for y in years:
        bad += len(fetch_year(args.province, y, args.force))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
