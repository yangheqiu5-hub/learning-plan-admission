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

HERE = os.path.dirname(os.path.abspath(__file__))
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
}
PROVINCE_NAME = {"beijing": "北京"}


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


# ── 解析：一分一段 ────────────────────────────────────────────────────────
def parse_fenduan(pdf_path):
    """分数分布 PDF → [{score, gt, count, cum}]；首行「NNN分以上」记 gt=True。"""
    import fitz

    doc = fitz.open(pdf_path)
    lines = [ln.strip() for page in doc for ln in page.get_text("text").splitlines() if ln.strip()]
    out, i = [], 0
    while i < len(lines):
        m = re.fullmatch(r"(\d{3})分以上", lines[i])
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


def _validate(groups, rank):
    problems = []
    if not groups:
        problems.append("投档线为空")
    else:
        seqs = [r["seq"] for r in groups]
        if sorted(seqs) != list(range(1, max(seqs) + 1)):
            problems.append("序号不连续 1..%d（有 %d 条）" % (max(seqs), len(seqs)))
        bad_score = [r for r in groups if not (200 <= r.get("score", 0) <= 750)]
        if bad_score:
            problems.append("分数越界 %d 条" % len(bad_score))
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


def fetch_year(province, year, force=False):
    conf = PAGES[province][year]
    html_t, links_t = _pdf_links(conf["toudang"])
    html_f, links_f = _pdf_links(conf["fenduan"])
    for label, html in (("投档线", html_t), ("分数分布", html_f)):
        if "本科普通批" not in html and label == "投档线":
            raise SystemExit("%d %s 公告页里没有「本科普通批」字样，页面可能改版" % (year, label))
    url_t = _pick_pdf(links_t, ("本科普通批", "投档线"))
    url_f = _pick_pdf(links_f, ("考生分数分布",), avoid=("单考",))
    if not url_t or not url_f:
        raise SystemExit("%d 附件没找到：投档线=%s 分数分布=%s" % (year, url_t, url_f))

    path_t, data_t = _download(url_t, "%s_%d_toudang.pdf" % (province, year), force)
    path_f, data_f = _download(url_f, "%s_%d_fenduan.pdf" % (province, year), force)
    groups, bad, missing = parse_toudang(path_t)
    rank = parse_fenduan(path_f)
    problems = _validate(groups, rank)

    os.makedirs(os.path.join(OUT_ROOT, province), exist_ok=True)
    out_path = os.path.join(OUT_ROOT, province, "%d.json" % year)
    doc = {
        "_doc": "省级考试院官方「本科普通批投档线 + 考生分数分布（一分一段）」解析结果。"
                "投档线=院校专业组最低投档总分（同分再比语文/数学/外语单科），不是录取承诺；"
                "一分一段的 cum 为该分数的全市累计位次上限。跨年只能看趋势，不能直接套用。",
        "province": PROVINCE_NAME.get(province, province),
        "year": year,
        "batch": "本科普通批",
        "fetched": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "sources": {
            "toudang": {"page": conf["toudang"], "pdf": url_t, "md5": hashlib.md5(data_t).hexdigest(),
                        "bytes": len(data_t)},
            "fenduan": {"page": conf["fenduan"], "pdf": url_f, "md5": hashlib.md5(data_f).hexdigest(),
                        "bytes": len(data_f)},
        },
        "parser": {"name": "fetch_admission.py", "version": 1},
        "stats": {"groups": len(groups), "schools": len({r["school_code"] for r in groups}),
                  "score_rows": len(rank),
                  "score_min": min((r["score"] for r in groups), default=None),
                  "score_max": max((r["score"] for r in groups), default=None),
                  "bad_lines": len(bad), "missing_seq": missing[:20]},
        "groups": groups,
        "score_rank": rank,
    }
    json.dump(doc, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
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
            pr = _validate(doc.get("groups") or [], doc.get("score_rank") or [])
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
