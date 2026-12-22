# -*- coding: utf-8 -*-
"""qc_file_catalog_check.py —— 文件级目录表与短名单质量闸的离线自检（2026-12-21）。

测什么（不依赖服务、不调模型）：
    1. body_keys 的 df 阈值随语料规模缩放（千篇语料下不再写死 8）；
       「孩子/学习/升学」这类超高频词仍被滤掉（防短名单区分度被稀释）。
    2. 校额到校：同义词表把「校额到校」映射到「体制内升学路径」，admission 短名单
       必须收录 07-体制内升学路径.md（原 body_keys 丢词 + 6 份核心页硬下发的双重堵点）。
    3. 短名单质量闸（MIN_SHORTLIST_SCORE=3）：非核心命中为 0 或最高分过低时返回
       None（回退 v9 分类召回），不许把纯核心页/泛词命中硬发成短名单。
    4. 关键金标题短名单行为锁：校额到校必含 07；注意力两题走质量闸回退（None）。
    5. 第5讲检索词行与题3短名单召回（ADR-0097）：源文件头部「> 检索词」、
       kb_files 第5讲行 keys 含检索词、题3短名单含第5讲；防源文件丢词/重建回滚。

用法：
    python .venv/Scripts/python.exe tests/offline/qc_file_catalog_check.py
口径：任何一条 ❌ 都 exit 1。
"""
import importlib.util
import json
import os
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import layers.file_catalog as fc  # noqa: E402

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    if cond:
        print("  ✅ %s" % name)
    else:
        FAIL += 1
        print("  ❌ %s%s" % (name, ("：" + str(detail)) if detail else ""))


def load_build():
    spec = importlib.util.spec_from_file_location(
        "build_kb_files", os.path.join(ROOT, "tools", "build_kb_files.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cfg_with(catalog="data/kb_files.jsonl"):
    return {"rag": {"file_select": {"enabled": True, "catalog": catalog,
                                    "shortlist": 20, "min_files": 6}}}


def lesson5_path():
    """第5讲源文件：兼容 qicheng-consult 与 twin worktree 两种位置。"""
    rel = os.path.join("doc", "ruku", "选科", "选科15讲内容_RAG版",
                       "第5讲-选考组合解析·3+1+2模式-授课版.md")
    candidates = [os.path.join(os.path.dirname(ROOT), rel),
                  os.path.join(os.path.dirname(os.path.dirname(ROOT)), rel)]
    for p in candidates:
        if os.path.isfile(p):
            return p
    return candidates[0]


def header_terms(path):
    """按 build_kb_files.parse_header 的口径读前 80 行的「> 检索词：」行。"""
    try:
        with open(path, encoding="utf-8-sig") as f:
            for i, line in enumerate(f):
                if i >= 80:
                    break
                s = line.strip()
                if s.startswith("> 检索词："):
                    return s[len("> 检索词："):].strip()
    except OSError:
        return ""
    return ""


def main():
    print("[1] body_keys 的 df 阈值随语料规模缩放")
    bkb = load_build()
    check("小语料保底 8（_max_df(10) == 8）", bkb._max_df(10) == 8, bkb._max_df(10))
    check("1043 篇阈值随规模放大（> 8）", bkb._max_df(1043) > 8, bkb._max_df(1043))
    # df=59 的「校额」可进候选；df=228 的「孩子」仍被滤掉
    got = bkb.pick_body_keys({"校额": 17}, {"校额": 59}, 1043)
    check("df=59 的校额可进入候选", "校额" in got, got)
    got2 = bkb.pick_body_keys({"孩子": 20}, {"孩子": 228}, 1043)
    check("df=228 的超高频「孩子」仍被滤掉", got2 == "", got2)

    print("\n[2] 目录表本身：超高频词不进 body_keys、校额到校靠同义词表命中")
    rows = fc.load_catalog()
    check("目录表非空（rows >= 400）", len(rows) >= 400, len(rows))
    for w in ("孩子", "学习", "升学"):
        n = sum(1 for r in rows if w in str(r.get("body_keys") or ""))
        check("超高频 %s 不出现在任何 body_keys" % w, n == 0, n)
    row07 = [r for r in rows if str(r.get("file") or "") == "07-体制内升学路径.md"]
    check("目录表含 07-体制内升学路径.md", len(row07) == 1, len(row07))
    ag = fc.load_alias()
    check("同义词表含 校额到校 → 体制内升学路径 映射",
          "校额到校" in ag and any("体制内升学路径" in x for x in ag["校额到校"]),
          ag.get("校额到校"))

    print("\n[3] 短名单质量闸：校额到校命中 07；注意力两题回退")
    cfg = cfg_with()
    st = {}
    sl = fc.shortlist("校额到校是什么", "admission", cfg, stats=st)
    check("校额到校 admission 短名单非空", bool(sl), sl)
    check("短名单含 07-体制内升学路径.md",
          bool(sl) and "07-体制内升学路径.md" in sl, (sl or [])[:8])
    check("短名单记账 rule_top_score >= MIN_SHORTLIST_SCORE",
          st.get("top_score", 0) >= fc.MIN_SHORTLIST_SCORE, st)
    check("成功分支 gate=ok", st.get("gate") == "ok", st.get("gate"))
    st2 = {}
    sl2 = fc.shortlist("孩子注意力不集中怎么办", "learning", cfg, stats=st2)
    check("注意力一题（非核心最高分 2 < 3）返回 None 回退 v9",
          sl2 is None and st2.get("top_score", 99) < fc.MIN_SHORTLIST_SCORE, (sl2, st2))
    check("弱命中回退 gate=weak-top", st2.get("gate") == "weak-top", st2.get("gate"))
    st3 = {}
    sl3 = fc.shortlist("孩子写作业注意力不集中怎么回事", "learning", cfg, stats=st3)
    check("注意力二题同样走质量闸回退",
          sl3 is None and st3.get("top_score", 99) < fc.MIN_SHORTLIST_SCORE, (sl3, st3))
    st4 = {}
    sl4 = fc.shortlist("数学计算总出错怎么练", "learning", cfg, stats=st4)
    check("数学计算题仍走回退（分数>0 不足 6 份的既有条件）", sl4 is None, (sl4, st4))
    check("MIN_SHORTLIST_SCORE 锁在 3（硬编码，不入 config）",
          fc.MIN_SHORTLIST_SCORE == 3, fc.MIN_SHORTLIST_SCORE)

    print("\n[4] 质量闸：只有核心页加分时不得下发（合成目录表）")
    tmp = tempfile.mkdtemp(prefix="qc_cat_")
    cat = os.path.join(tmp, "kb_files_test.jsonl")
    try:
        cores = ("01-001_1.1一句话定义.md", "02-012_1.1模式总览对比.md",
                 "04-029_1.1北京的制度定性.md", "04-030_1.2与3+1+2省份的硬对比（避免用错攻略）.md",
                 "05-051_3.完整21级档位表（请直接保存，后续所有分析都要回看这张表.md",
                 "06-070_1.1政策背景：2021版《选考科目要求指引》.md")
        with open(cat, "w", encoding="utf-8", newline="\n") as f:
            for name in cores:
                f.write(json.dumps({"file": name, "rel": "选科/" + name, "cat": "C",
                                    "title": "", "keys": "", "path": "", "scope": "",
                                    "heads": "", "body_keys": "", "core": False}) + "\n")
            f.write(json.dumps({"file": "无关文件A.md", "rel": "选科/无关文件A.md", "cat": "C",
                                "title": "无关", "keys": "", "path": "", "scope": "",
                                "heads": "", "body_keys": "", "core": False}) + "\n")
        st5 = {}
        sl5 = fc.shortlist("完全对不上的问题", "admission", cfg_with(cat), stats=st5)
        check("只有核心页命中（非核心=0）→ 返回 None 回退",
              sl5 is None and st5.get("noncore_n") == 0, (sl5, st5))
        check("核心页-only 回退 gate=core-only", st5.get("gate") == "core-only", st5.get("gate"))
    finally:
        try:
            os.remove(cat)
        except OSError:
            pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass

    print("\n[5] 早退分支（范围内文件 <= min_files）记账语义正确")
    tmp2 = tempfile.mkdtemp(prefix="qc_cat2_")
    cat2 = os.path.join(tmp2, "kb_files_small.jsonl")
    try:
        with open(cat2, "w", encoding="utf-8", newline="\n") as f:
            for i in range(5):
                f.write(json.dumps({"file": "小语料%d.md" % i, "rel": "规划/小语料%d.md" % i,
                                    "cat": "P", "title": "小语料%d" % i, "keys": "",
                                    "path": "", "scope": "", "heads": "", "body_keys": "",
                                    "core": False}) + "\n")
        st6 = {}
        cfg_small = {"rag": {"file_select": {"enabled": True, "catalog": cat2,
                                             "shortlist": 20, "min_files": 6}}}
        sl6 = fc.shortlist("随便问问", "", cfg_small, stats=st6)
        check("范围内文件 <= min_files → 全给（早退不改打分）",
              isinstance(sl6, list) and len(sl6) == 5, sl6)
        check("早退 stats：rule_n=5、noncore_n=None、top_score=None、gate=small-scope",
              st6.get("rule_n") == 5 and st6.get("noncore_n") is None
              and st6.get("top_score") is None and st6.get("gate") == "small-scope", st6)
    finally:
        try:
            os.remove(cat2)
        except OSError:
            pass
        try:
            os.rmdir(tmp2)
        except OSError:
            pass

    print("\n[6] 第5讲检索词行与题3短名单召回（ADR-0097）")
    src5 = lesson5_path()
    check("第5讲源文件存在", os.path.isfile(src5), src5)
    terms = header_terms(src5)
    check("源文件头部含检索词行「3+1+2|物理类|选科组合」",
          all(t in terms for t in ("3+1+2", "物理类", "选科组合")), terms)
    row5 = [r for r in rows if "第5讲-选考组合解析·3+1+2模式-授课版" in str(r.get("file") or "")]
    check("目录表第5讲行唯一", len(row5) == 1, len(row5))
    check("kb_files 第5讲行 keys 已带检索词",
          bool(row5) and all(t in str(row5[0].get("keys") or "") for t in
                             ("3+1+2", "物理类", "选科组合")),
          (row5 or [{}])[0].get("keys"))
    q3 = "新高考3+1+2模式下，物理类有哪些选科组合"
    st7 = {}
    sl7 = fc.shortlist(q3, "admission", cfg, stats=st7)
    check("题3短名单非空且 gate=ok", bool(sl7) and st7.get("gate") == "ok", st7)
    check("题3短名单含第5讲-选考组合解析·3+1+2模式-授课版",
          bool(sl7) and any("第5讲-选考组合解析·3+1+2模式-授课版" in str(f) for f in sl7),
          (sl7 or [])[:10])

    print("")
    if FAIL:
        print("❌ %d 项未过" % FAIL)
        return 1
    print("✅ 目录表与短名单质量闸口径全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
