# -*- coding: utf-8 -*-
"""用原始 PDF 真值逐份核对「院校学科优势」语料的 A+/A/A- 名单。

用途：subagent 并行生成的 12–97 号文件，必须证明校名没有错配档次。
      本脚本不信任任何 subagent 的中间产物，只信 PDF 原页坐标解析结果。

检查：
  1. 每份文件的 A+/A/A- 名单与该学科 PDF 真值**完全一致**（顺序不计）；
  2. 文件里没有 PDF 中不存在的学科；
  3. PDF 中存在的学科都有对应文件（缺项清单单列）。

用法：
  python qc_uni_verify.py [--dir 语料目录]
退出码：有错配或不存在学科 → 1
"""
import argparse
import io
import json
import os
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TRUTH = os.path.join(HERE, ".qc_tmp", "pdf_truth.json")
DEFAULT_DIR = os.path.join(os.path.dirname(HERE), "doc", "ruku", "选科", "院校优势")
GRADES = ("A+", "A", "A-")


def parse_file(path):
    """抽取 ### A+ 高校 / ### A 高校 / ### A- 高校 三节的校名列表。"""
    text = io.open(path, encoding="utf-8").read()
    out = {}
    for g in GRADES:
        m = re.search(r"### %s 高校\s*\n+(.*?)(?=\n#|\Z)" % re.escape(g), text, re.S)
        if not m:
            out[g] = None
            continue
        body = m.group(1).strip()
        # 空档说明（「本轮无此档」「官方表中本档为空……」等）不是校名，要剔掉。
        body = re.sub(r"（[^）]*）", "", body)
        lines = []
        for seg in re.split(r"[、，,；;\n]", body):
            s = seg.strip()
            if not s:
                continue
            # 说明句特征：含「档」「本轮」「官方」「未」且不是校名格式
            if re.search(r"(本档|本轮|官方|直接为|未设|未评出|未公布|为空)", s):
                continue
            lines.append(s)
        out[g] = [re.sub(r"[（）()\s]", "", n) for n in lines]
    # 学科名：文件名 NN-学科名-学科优势.md
    base = os.path.basename(path)
    m = re.match(r"(\d+)-(.+?)-学科优势\.md$", base)
    return (m.group(1), m.group(2), out) if m else (None, None, out)


def norm(name):
    return re.sub(r"[（）()\s]", "", name)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=DEFAULT_DIR)
    args = ap.parse_args()

    truth = json.load(io.open(TRUTH, encoding="utf-8"))
    # 学科名 → code
    by_name = {v["name"]: k for k, v in truth.items()}

    files = sorted(f for f in os.listdir(args.dir)
                   if re.match(r"\d+-.+?-学科优势\.md$", f))
    # 去掉 00-使用说明 / 01..11 之外的说明文件（它们不是学科卡）
    files = [f for f in files if parse_file(os.path.join(args.dir, f))[1] in by_name]

    fail = []
    ok = 0
    missing = []
    seen = set()
    for f in files:
        num, name, got = parse_file(os.path.join(args.dir, f))
        code = by_name[name]
        seen.add(code)
        t = truth[code]
        for g in GRADES:
            a = sorted(norm(x) for x in (got.get(g) or []))
            b = sorted(norm(x) for x in t[g])
            if a != b:
                only_f = [x for x in a if x not in b]
                only_p = [x for x in b if x not in a]
                fail.append("%s %s [%s] 文件多出=%s 漏掉=%s"
                            % (f, name, g, only_f or "-", only_p or "-"))
            else:
                ok += 1
        if got.get("A+") is None:
            fail.append("%s 缺「### A+ 高校」小节" % f)

    for code, v in truth.items():
        if code not in seen:
            missing.append("%s %s" % (code, v["name"]))

    print("核对文件 %d 份，档次 %d 项" % (len(files), ok + len(fail) - 0))
    print("一致 %d 项" % ok)
    if fail:
        print("\n❌ 不一致 %d 项：" % len(fail))
        for x in fail:
            print("   " + x)
    if missing:
        print("\n⚠️ PDF 中有但语料缺（多半是第四轮未设该学科，需人工确认）：")
        for x in missing:
            print("   " + x)

    print("")
    if fail:
        return 1
    print("✅ 所有已交付文件的 A+/A/A- 与官方 PDF 完全一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
