# -*- coding: utf-8 -*-
"""院校学科优势语料入库自检（ADR-0078）。

用途：确认「院校 × 学科优势」语料已正确入库，且溯源信息完整——
      当年家长反馈的「问了有哪些大学，答不出来」就是这里缺语料导致的。

检查项：
  1. 语料文件齐全（doc/ruku/选科/院校优势/*.md，含 00 说明与各学科文件）；
  2. 入库清单（入库清单.jsonl）有全部学科卡（不含 _ 开头的任务书/生成脚本），
     且 src_ids 指向学科评估与双一流；
  3. sources.jsonl 有 S-N60（第四轮学科评估）与 S-N61（第二轮双一流）两条来源；
  4. kb_files.jsonl 已收录，cred 为官方口径、year 为 2017；
  5. kb_scope.json 里 learning 与 career 都能检索到该目录；
  6. （可选 --url）在线检索桥确实能返回这些文件，且带 publish_date 与链接。

用法：
  python qc_uni_corpus.py
  python qc_uni_corpus.py --url http://127.0.0.1:7871

预置：离线部分不需要任何服务；--url 需要桥接已启动。
"""

import io
import json
import os
import sys
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 云端部署目录与仓库同级布局不同（/opt/qicheng/qicheng-consult 旁边才是 doc/ 和 kb/），
# 用 QC_BASE 指过去；本地不设就用仓库的上一级。
BASE = os.environ.get("QC_BASE") or os.path.dirname(ROOT)
RUKU = os.path.join(BASE, "doc", "ruku")
CORPUS_DIR = os.path.join(RUKU, "选科", "院校优势")
KB_DIR = os.environ.get("KB_SOURCE_DIR", r"D:\项目\261111高中选科\kb")
MANIFEST = os.path.join(KB_DIR, "rag入库包", "入库清单.jsonl")
SOURCES = os.path.join(KB_DIR, "sources.jsonl")

FAIL = []


def check(ok, msg):
    print(("  ✅ " if ok else "  ❌ ") + msg)
    if not ok:
        FAIL.append(msg)


def read_jsonl(path):
    if not os.path.isfile(path):
        return []
    with io.open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def main():
    print("== 1/5 语料文件 ==")
    md = sorted(x for x in os.listdir(CORPUS_DIR) if x.endswith(".md")) if os.path.isdir(CORPUS_DIR) else []
    # _ 开头的是任务书/生成脚本，不是语料，不入清单
    md = [x for x in md if not x.startswith("_")]
    check(len(md) >= 12, "语料文件数 %d（应 ≥12）" % len(md))
    for need in ("物理学", "生物学"):
        check(any(need in x for x in md), "存在 %s 学科文件" % need)
    check(any(x.startswith("00-") for x in md), "存在使用说明（00-）")

    print("== 2/5 入库清单 ==")
    rows = {r["file"]: r for r in read_jsonl(MANIFEST)}
    hit = [x for x in md if x in rows]
    check(len(hit) == len(md), "入库清单覆盖 %d/%d 份" % (len(hit), len(md)))
    if hit:
        r = rows[hit[0]]
        ids = r.get("src_ids") or []
        check(bool(ids), "入库清单 src_ids 非空（%r）" % (ids,))
        check(r.get("credibility") == "官方规则", "credibility = 官方规则（实为 %r）" % r.get("credibility"))

    print("== 3/5 溯源来源 ==")
    srcs = {s["src_id"]: s for s in read_jsonl(SOURCES)}
    # src_id 随各库清单编号走：本地库是 S-N60/S-N61，云端库是 S-38/S-39。
    # 按「标题+发行方」认来源，不按 id 认，否则换个库就废。
    def find_src(*words):
        # 标题可能多行命中（老库里「双一流 42 所与 95 所…」也含这两个字），
        # 优先取带文号的那条：只有正式名单文件才有文号。
        cands = [s for s in srcs.values()
                 if all(w in str(s.get("title") or "") for w in words)]
        cands.sort(key=lambda s: (0 if s.get("doc_no") else 1, str(s.get("src_id") or "")))
        return cands[0] if cands else {}
    s60 = find_src("学科评估")
    s61 = find_src("双一流")
    check(bool(s60), "sources.jsonl 有学科评估来源（%s）" % (s60.get("src_id") or "—"))
    check("2017" in str(s60.get("published")), "学科评估来源发布日期为 2017（实为 %r）" % s60.get("published"))
    check("moe.gov.cn" in str(s60.get("url")), "学科评估来源指向教育部官网")
    check(bool(s61), "sources.jsonl 有双一流来源（%s）" % (s61.get("src_id") or "—"))
    check("教研函" in str(s61.get("doc_no")), "双一流来源带文号（实为 %r）" % s61.get("doc_no"))
    # 入库清单里的 src_ids 必须能在这份 sources.jsonl 里查到
    if hit:
        ids = rows[hit[0]].get("src_ids") or []
        check(all(i in srcs for i in ids), "入库清单 src_ids 均可在本库溯源表查到 %r" % ids)

    print("== 4/5 kb_files 目录卡 ==")
    kb = read_jsonl(os.path.join(ROOT, "data", "kb_files.jsonl"))
    mine = [r for r in kb if "/院校优势/" in (r.get("rel") or "")]
    check(len(mine) >= 12, "kb_files 收录 %d 份" % len(mine))
    if mine:
        r = mine[0]
        check("官方" in (r.get("cred") or ""), "cred 标为官方口径（实为 %r）" % r.get("cred"))
        check(str(r.get("year")) == "2017", "year = 2017（实为 %r）" % r.get("year"))

    print("== 5/5 检索作用域 ==")
    scope_path = os.path.join(ROOT, "data", "kb_scope.json")
    scope = json.load(io.open(scope_path, encoding="utf-8"))
    for agent in ("learning", "career"):
        globs = scope.get("agents", {}).get(agent) or []
        check(any("院校优势" in g for g in globs), "%s 作用域含选科/院校优势" % agent)

    url = None
    if "--url" in sys.argv:
        url = sys.argv[sys.argv.index("--url") + 1]
        print("== 在线检索桥：%s ==" % url)
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        body = json.dumps({"query": "物理学和生物学方向有哪些大学 学科优势",
                           "k": 6, "category": "选科"}).encode()
        req = urllib.request.Request(url.rstrip("/") + "/search", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            d = json.loads(op.open(req, timeout=90).read())
        except Exception as exc:  # noqa: BLE001 - 报告出来比崩掉有用
            check(False, "检索桥请求失败：%s" % exc)
            d = {}
        items = d.get("items") or []
        names = [it.get("source") or "" for it in items]
        check(any("学科优势" in n for n in names), "检索结果含院校学科优势文件")
        good = [it for it in items if it.get("publish_date") and it.get("links")]
        check(bool(good), "命中条目带发布日期与官方链接（%d 条）" % len(good))

    print()
    if FAIL:
        print("❌ %d 项未通过" % len(FAIL))
        for f in FAIL:
            print("   - " + f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
