#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从升学政策语料的 frontmatter 生成溯源清单（ADR-0094 A 段，2026-12-18）。

背景：桥接给证据挂官方链接（links）与依据链五字段（org/doc_no/published/
credibility）只查「溯源清单」——rag_bridge.py:kb_source_meta 读
`<KB_SOURCE_DIR>/rag入库包/入库清单.jsonl` + `<KB_SOURCE_DIR>/sources.jsonl`。
那份清单原本只覆盖选科语料（S-xx），升学政策 628 篇一条都没有，于是
证据 links 恒空、发文机关/文号也空——家长看到的回答没有官方原文链接。

本脚本把升学政策 628 篇的 frontmatter（原文URL/标题/文号/发文机关/发布日期/
文件性质）抽成同一格式的两份清单，输出到 `doc/ruku/升学政策/rag溯源/`，
由桥接按多目录（os.pathsep 分隔）合并加载：
  - sources.jsonl   每个唯一原文 URL 一条（src_id 用 P- 前缀，避开选科 S-xx）
  - 入库清单.jsonl  每个文件一条（file → src_ids，credibility/credibility_basis）

用法（从 D:\\项目\\261106 下）：
  python qicheng-consult/tools/gen_policy_sources.py            # 生成
  python qicheng-consult/tools/gen_policy_sources.py --stats    # 只打印统计
  python qicheng-consult/tools/gen_policy_sources.py --dry      # 不落盘
"""
import argparse
import collections
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CORPUS = os.path.join(ROOT, "doc", "ruku", "升学政策", "北京")
OUT_DIR = os.path.join(ROOT, "doc", "ruku", "升学政策", "rag溯源")

# frontmatter 字段别名（历史演进出多套写法，都吃）
ALIAS = {
    "title": ("标题", "主件标题"),
    "url": ("原文URL", "原文链接", "URL", "来源"),   # 「来源」只在值里能抽出 http 时采用
    "doc_no": ("文号",),
    "issuer": ("发文机关", "发布机关"),
    "published": ("发布日期", "成文日期"),
    "prop": ("文件性质", "性质", "件性质"),
    "level": ("层级",),
    "source_col": ("来源栏目", "来源"),
    "sha1": ("sha1",),
}
NULLS = {"", "无", "待核", "待确认", "无文号", "—", "-", "null", "None", "n/a"}

# 文件性质 → (credibility, credibility_basis)
# basis: own=本文即原文（逐条核实）；doc=文档级继承（整理/摘录/解读）
OWN_WORDS = ("原文", "全文", "规范性文件", "附件正文", "通知", "报名", "招生计划",
             "工作安排", "简章", "细则", "意见", "办法", "方案", "问答")
SECOND_WORDS = ("整理", "摘录", "要点", "重组", "转写", "对照", "索引", "解读",
                "数据", "名录", "名单", "媒体", "说明", "公告", "列表", "汇总",
                "对照表", "自建")


def fm_block(path):
    text = open(path, encoding="utf-8", errors="replace").read()
    m = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.S)
    return m.group(1) if m else ""


def fm_kv(block):
    d = {}
    for line in block.splitlines():
        if not line or line[0] in " \t-":
            continue          # 缩进续行/列表项不取（frontmatter 值取首行足够）
        m = re.match(r"^([^:：]{1,20})[:：]\s*(.*)$", line)
        if m:
            k, v = m.group(1).strip(), m.group(2).strip().strip('"').strip("'")
            if k not in d:
                d[k] = v
    return d


def pick(d, key):
    for k in ALIAS[key]:
        v = d.get(k)
        if v is not None:
            return v
    return ""


def clean(v):
    v = (v or "").strip()
    if v in NULLS or v.startswith("待核") or v.startswith("待确认"):
        return ""
    # 语料整理时的占位机关名（37 篇：「（待确认）东城区教育行政部门」）——
    # 不是真实机关名，宁可不挂也不把占位文字印到家长看到的依据链里
    if v.startswith("（待确认）") or v.startswith("(待确认)"):
        return ""
    return v


URL_RE = re.compile(r"https?://[^\s；;，,）)\]]+")
# frontmatter 没写原文URL 的篇（2026-12-18 实测 21 篇）：退一步从正文 meta 行抽。
# 只认整理者手写的出处标签行，不扫任意正文链接（正文里的表格/参考链接语义不确定）。
BODY_META_RE = re.compile(
    r"^\s*(?:>\s*)?(?:原文URL|原文|页面|来源)\s*[:：]\s*(https?://[^\s；;，,）)\]]+)",
    re.M)


def urls_of(v):
    v = v or ""
    if not v:
        return []
    return URL_RE.findall(v)


def body_urls(path):
    text = open(path, encoding="utf-8", errors="replace").read()
    out = []
    for m in BODY_META_RE.finditer(text):
        out.append(m.group(1))
    return out


def norm_date(v):
    m = re.match(r"^(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", v or "")
    if not m:
        return ""
    return "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))


def credibility_of(prop):
    p = prop or ""
    if any(w in p for w in SECOND_WORDS) and not any(w in p for w in ("原文", "全文")):
        return "官方依据整理", "doc"
    if any(w in p for w in OWN_WORDS):
        return "官方口径", "own"
    if any(w in p for w in SECOND_WORDS):
        return "官方依据整理", "doc"
    return "官方发布", "doc"


# 多篇引用同一 URL 时，挑「最像原文主篇」的那篇做 src 的五字段（标题/文号/机关/日期），
# 避免派生分析篇（整理/转写/对照）把 URL 的标题张冠李戴。全不满足则取首篇。
PRIMARY_PROP = ("原文", "通知", "规范性文件", "计划", "方案", "意见", "细则",
                "办法", "规定", "数据", "名录", "名单")
DERIVED_PROP = ("整理", "转写", "对照", "摘录", "重组", "汇总", "解读")


def pick_primary(rows):
    for r in rows:
        p = r["prop"] or ""
        if any(w in p for w in PRIMARY_PROP) and not any(w in p for w in DERIVED_PROP):
            return r
    return rows[0]


def clean_title(t):
    # 文件名兜底来的标题带「MM-DD_」前缀，去掉
    return re.sub(r"^\d{2}-\d{2}_", "", t or "").strip()


def scan():
    files = []
    for dp, _dns, fns in os.walk(CORPUS):
        for fn in fns:
            if fn.endswith(".md"):
                files.append(os.path.join(dp, fn))
    files.sort()
    out = []
    for path in files:
        rel = os.path.relpath(path, CORPUS).replace("\\", "/")
        d = fm_kv(fm_block(path))
        urls = urls_of(pick(d, "url"))
        src_from = "frontmatter"
        if not urls:
            urls = body_urls(path)
            src_from = "body" if urls else ""
        # 去重保序（一篇可能同一 URL 写两遍）
        seen, uniq = set(), []
        for u in urls:
            if u not in seen:
                seen.add(u)
                uniq.append(u)
        title = clean(pick(d, "title")) or os.path.splitext(os.path.basename(path))[0]
        issuer = clean(pick(d, "issuer"))
        if not issuer:                    # 目录语义兜底（不是猜机关，是归档目录的事实）
            if rel.startswith("考试院-"):
                issuer = "北京教育考试院"
            elif rel.startswith("市教委-"):
                issuer = "北京市教育委员会"
        published = norm_date(pick(d, "published"))
        if not published:                 # 文件名日期前缀（如 2026-04-03_…）
            published = norm_date(os.path.basename(path)[:11])
        out.append({
            "file": os.path.basename(path),
            "rel": rel,
            "title": title,
            "urls": uniq,
            "url_from": src_from,
            "doc_no": clean(pick(d, "doc_no")),
            "issuer": issuer,
            "published": published,
            "prop": clean(pick(d, "prop")),
            "level": clean(pick(d, "level")),
            "source_col": clean(pick(d, "source_col")),
        })
    return out


def build(rows):
    """rows → (sources, manifest)。URL 去重（多篇共用一个 src_id）；一篇多 URL 全挂。"""
    by_url = collections.OrderedDict()
    for r in rows:
        for u in r["urls"]:
            by_url.setdefault(u, []).append(r)
    sources = []
    for i, (u, rs) in enumerate(by_url.items(), 1):
        p = pick_primary(rs)
        notes = "层级：%s" % (p["level"] or "未标")
        if p["source_col"]:
            notes += " ｜ 来源栏目：%s" % p["source_col"][:60]
        if len(rs) > 1:
            notes += " ｜ 共 %d 篇语料引用此页" % len(rs)
        sources.append({
            "src_id": "P-%04d" % i,
            "doc_no": p["doc_no"] or None,
            "title": clean_title(p["title"])[:80],
            "issuer": p["issuer"],
            "published": p["published"] or "—",
            "date_basis": "frontmatter 发布日期" if p["url_from"] == "frontmatter" else "正文 meta 行",
            "url": u,
            "url_status": "ok",
            "level": "官方规则",
            "occurrences": None,
            "cited_docs": [],
            "used_by_facts": [],
            "notes": notes,
        })
    id_of = {s["url"]: s["src_id"] for s in sources}
    manifest = []
    for r in rows:
        cred, basis = credibility_of(r["prop"])
        manifest.append({
            "file": r["file"],
            "chunk_id": None,
            "fact_id": None,
            "src_ids": [id_of[u] for u in r["urls"]],
            "credibility": cred,
            "credibility_basis": basis,
        })
    return sources, manifest


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stats", action="store_true", help="只打印统计，不落盘")
    ap.add_argument("--dry", action="store_true", help="生成但不写文件")
    ap.add_argument("--sample", type=int, default=0, help="抽样打印 N 条")
    args = ap.parse_args()

    rows = scan()
    srcs, manifest = build(rows)
    with_url = [r for r in rows if r["urls"]]
    without = [r for r in rows if not r["urls"]]

    print("文件数 %d | 有原文URL %d | 无URL %d" % (len(rows), len(with_url), len(without)))
    print("唯一 URL（sources 条数）%d" % len(srcs))
    print("URL 来源：frontmatter %d 篇 / 正文 meta 行 %d 篇"
          % (sum(1 for r in rows if r["url_from"] == "frontmatter"),
             sum(1 for r in rows if r["url_from"] == "body")))
    print("属性分布：%s" % collections.Counter(credibility_of(r["prop"])[0] for r in rows).most_common())
    print("层级分布：%s" % collections.Counter(r["level"] or "(无)" for r in rows).most_common(8))
    multi = [r for r in with_url if len(r["urls"]) > 1]
    print("多 URL 篇数（全挂）%d" % len(multi))
    miss_issuer = [r["file"] for r in with_url if not r["issuer"]]
    miss_docno = [r["file"] for r in with_url if not r["doc_no"]]
    print("有URL但缺发文机关 %d 篇 | 缺文号 %d 篇" % (len(miss_issuer), len(miss_docno)))
    if without:
        print("无 URL 文件（桥接 B 段正文兜底对象）：")
        for r in without:
            print("   -", r["rel"])
    if args.sample:
        import random
        random.seed(7)
        for r in random.sample(with_url, min(args.sample, len(with_url))):
            print("  [样例] %s\n         urls=%s\n         no=%s | issuer=%s | date=%s | prop=%s"
                  % (r["rel"], r["urls"], r["doc_no"] or "-", r["issuer"] or "-",
                     r["published"] or "-", r["prop"] or "-"))
    if args.stats or args.dry:
        return

    os.makedirs(os.path.join(OUT_DIR, "rag入库包"), exist_ok=True)
    sp = os.path.join(OUT_DIR, "sources.jsonl")
    mp = os.path.join(OUT_DIR, "rag入库包", "入库清单.jsonl")
    with open(sp, "w", encoding="utf-8", newline="\n") as f:
        for s in srcs:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    with open(mp, "w", encoding="utf-8", newline="\n") as f:
        for m in manifest:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    print("已写入：%s（%d 条）" % (sp, len(srcs)))
    print("已写入：%s（%d 条）" % (mp, len(manifest)))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
