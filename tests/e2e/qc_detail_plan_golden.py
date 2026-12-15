#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""详细规划 golden set 真实链路跑分（ADR-0055 D16）。

用法：
  python qc_detail_plan_golden.py --prepare-only        # 只跑离线 PlanBrief/课程地图/查询
  python qc_detail_plan_golden.py --url http://127.0.0.1:8781 --limit 20
  python qc_detail_plan_golden.py --url ... --compare-json old.json   # 和上一轮答案比胜率

输出 reports/detail_plan_<时间>.json + 控制台汇总（年级锚点率、教材锚点率、
表/问题链率、通用黑名单率、引用或缺口率、plan_check 通过率、p95 延迟）。
"""
import argparse
import json
import os
import statistics
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from core import curriculum, plan_brief, plan_check, plan_queries  # noqa: E402

CASES = os.path.join(ROOT, "data", "golden", "detail_plan_cases.json")


def load_cases():
    with open(CASES, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data["profile"], data["cases"]


def brief_of(case, base_profile):
    prof = dict(base_profile)
    prof.update(case.get("profile_override") or {})
    b = plan_brief.build_brief(case["q"], prof)
    entries = curriculum.for_brief(b)
    queries = plan_queries.build_plan_queries(b, entries)
    return prof, b, entries, queries


def offline(cases, base_profile):
    rows = []
    for c in cases:
        _, b, entries, queries = brief_of(c, base_profile)
        rows.append({
            "id": c["id"], "q": c["q"], "want_grade": c.get("grade") or "",
            "grade": b.get("grade"), "span": b.get("span"), "kind": b.get("kind"),
            "topic": b.get("topic"), "subjects": b.get("subjects"),
            "entries": [x["chapter"] for x in entries],
            "queries": [x["query"] for x in queries],
            "grade_hit": (not c.get("grade")) or b.get("grade") == c.get("grade"),
        })
    return rows


def post(url, path, payload, timeout=300):
    req = urllib.request.Request(url + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def chat(url, case, profile):
    t0 = time.time()
    body = {"question": case["q"], "child": profile,
            "deep_plan": {"ref_question": case["q"]}}
    resp = post(url, "/api/chat/stream", body)
    text = []
    for line in resp.read().decode("utf-8", "replace").splitlines():
        if not line.startswith("data:"):
            continue
        try:
            d = json.loads(line[5:].strip())
        except Exception:
            continue
        if d.get("t"):
            text.append(d["t"])
    ans = "".join(text)
    return ans, round(time.time() - t0, 1)


MARK = ("##",)

def summarize(rows, compare=None):
    n = len(rows) or 1
    r = {k: round(sum(1 for x in rows if x["metrics"].get(k)) / n, 3) for k in
         ("grade_anchor_count", "curriculum_anchor_count", "table_count",
          "problem_chain_count", "citation_count", "tail_complete")}
    r["plan_check_rate"] = round(sum(1 for x in rows if x["ok"]) / n, 3)
    r["generic_blacklist_rate"] = round(sum(1 for x in rows if x["metrics"].get("generic_blacklist_count")) / n, 3)
    r["gap_rate"] = round(sum(1 for x in rows if x["metrics"].get("gap_count")) / n, 3)
    lat = sorted(x["sec"] for x in rows if x.get("sec"))
    r["p95_sec"] = lat[max(0, int(len(lat) * 0.95) - 1)] if lat else None
    r["median_sec"] = statistics.median(lat) if lat else None
    if compare:
        r["win_rate"] = win_rate(rows, compare)
    return r


def win_rate(rows, compare):
    old = {x["id"]: x for x in compare.get("rows") or []}
    wins = 0
    for row in rows:
        o = old.get(row["id"])
        if not o:
            continue
        new_s = (row["ok"], row["metrics"].get("grade_anchor_count", 0),
                 row["metrics"].get("curriculum_anchor_count", 0),
                 -row["metrics"].get("generic_blacklist_count", 0))
        old_s = (o["ok"], o["metrics"].get("grade_anchor_count", 0),
                 o["metrics"].get("curriculum_anchor_count", 0),
                 -o["metrics"].get("generic_blacklist_count", 0))
        wins += 1 if new_s > old_s else 0
    return round(wins / (len(rows) or 1), 3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8781")
    ap.add_argument("--prepare-only", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ids", default="")
    ap.add_argument("--compare-json", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    profile, cases = load_cases()
    if args.ids:
        want = {x.strip() for x in args.ids.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in want]
    if args.limit:
        cases = cases[:args.limit]

    rows = offline(cases, profile)
    print("── 离线拆题（PlanBrief / 课程地图 / 分级查询）──")
    for r in rows:
        flag = "✅" if r["grade_hit"] else "❌"
        print("%s %-14s 年级=%-4s 类型=%-7s 主题=%-6s 教材=%s" % (
            flag, r["id"], r["grade"] or "-", r["kind"], r["topic"] or "-",
            "／".join(r["entries"]) or "（无）"))
        print("   查询：%s" % " ｜ ".join(r["queries"]))
    if args.prepare_only:
        ok = sum(1 for r in rows if r["grade_hit"])
        print("\n年级命中 %d/%d" % (ok, len(rows)))
        return 0 if ok == len(rows) else 1

    print("\n── 真实链路 /api/chat/stream ──")
    out_rows = []
    for c, r in zip(cases, rows):
        prof = dict(profile)
        prof.update(c.get("profile_override") or {})
        try:
            ans, sec = chat(args.url, c, prof)
        except Exception as exc:
            print("❌ %-14s 请求失败：%s" % (c["id"], exc))
            out_rows.append({"id": c["id"], "q": c["q"], "grade": r["grade"],
                             "ok": False, "sec": None, "answer": "",
                             "metrics": {}, "failed": ["请求失败：%s" % exc]})
            continue
        b = plan_brief.build_brief(c["q"], prof)
        entries = curriculum.for_brief(b)
        res = plan_check.check(ans, b, None, entries)
        print("%s %-14s %5.1fs %5d 字 失败=%d %s" % (
            "✅" if res["ok"] else "⚠️", c["id"], sec, len(ans), len(res["failed"]),
            "；".join(res["failed"])[:120]))
        out_rows.append({"id": c["id"], "q": c["q"], "grade": b.get("grade"),
                         "ok": res["ok"], "sec": sec, "answer": ans,
                         "metrics": res["metrics"], "failed": res["failed"]})

    cmp_data = None
    if args.compare_json and os.path.isfile(args.compare_json):
        with open(args.compare_json, "r", encoding="utf-8") as f:
            cmp_data = json.load(f)
    s = summarize(out_rows, cmp_data)
    print("\n── 汇总 ──")
    for k, v in s.items():
        print("  %-26s %s" % (k, v))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = args.out or os.path.join(ROOT, "reports", "detail_plan_%s.json" % stamp)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"when": stamp, "url": args.url, "summary": s, "rows": out_rows},
                  f, ensure_ascii=False, indent=1)
    print("\n报告：%s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
