"""联网 official 结果的主题/归属线上探针（ADR-0081/0089）。

手工探针，不进 deploy/push.sh：它要真打 Tavily、烧配额，返回又随日期变化，
所以只断言一条不变量——**官方条目必须命中查询主题词，且外省院校站/转载页
不得以 official 出现**。不期待标题与某次快照一致。

用法：
    python qc_web_probe.py                       # 默认读 core.config.CONFIG_PATH
    python qc_web_probe.py --config PATH
    python qc_web_probe.py --only 河北,上海 --workers 1

退出码：0 无违规且空手率达标；1 有违规；2 跳过；4 无违规但空手率超限
（空手率是检索质量指标：全空手的跑也能「违规 0」，那是真空绿，必须单独判）。
"""

import argparse
import copy
import io
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from core import websearch as _ws  # noqa: E402
from core.config import CONFIG_PATH  # noqa: E402

# 河北四问：这四条是 ADR-0081 的起因，每次探针都必须先跑。
FOUR = ("河北 等级赋分怎么算", "河北 赋分政策", "河北 高考赋分办法", "河北 再选科目 等级赋分")


def load_cfg(path):
    """读配置并固定探针口径；返回 None 表示跳过（文件不存在）。"""
    if not os.path.exists(path):
        print("跳过：找不到 config.json（%s）" % path)
        return None
    with io.open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg = copy.deepcopy(cfg)
    w = cfg.setdefault("web_search", {})
    w["official_first"] = True
    w["timeout"] = 6
    w["max_results"] = 4
    return cfg


def probe(q, cfg):
    """跑一条查询，返回 (query, results, violations)。"""
    rid = "probe:" + q[:10]
    terms = _ws._topic_terms(q)
    provs = _ws._provinces_in(q)
    try:
        out = _ws.search(q, cfg, rid)
    except Exception as exc:
        return q, [], [("检索异常", {"domain": type(exc).__name__,
                                     "title": str(exc)[:80], "tier": "-"})]
    bad = []
    for r in out:
        if r.get("tier") != "official":
            continue
        if terms and not _ws._topic_hit(r, terms):
            bad.append(("official 但不命中主题（terms=%s）" % "/".join(terms), r))
        elif r["domain"].endswith(".edu.cn") and not _ws.domain_in_province(r["domain"], provs):
            bad.append(("外省院校站/转载页 official（点名省=%s）" % ("/".join(provs) or "无"), r))
    return q, out, bad


def main():
    ap = argparse.ArgumentParser(description="联网 official 主题/归属线上探针（ADR-0081/0089）")
    ap.add_argument("--config", default=os.environ.get("QICHENG_CONFIG") or CONFIG_PATH,
                    help="config.json 路径（默认 core.config.CONFIG_PATH，可用环境变量 "
                         "QICHENG_CONFIG 指定生产配置）")
    ap.add_argument("--only", default="", help="只跑这些省，逗号分隔，如 河北,上海")
    ap.add_argument("--workers", type=int, default=4, help="并发数（默认 4）")
    ap.add_argument("--topic-grade", action="store_true",
                    help="强制打开语义主题判定（web_search.topic_grade）")
    ap.add_argument("--max-empty-ratio", type=float, default=0.34,
                    help="空手查询占比上限，超过按 exit 4 报（默认 0.34）")
    args = ap.parse_args()

    cfg = load_cfg(args.config)
    if cfg is None:
        return 2
    w = cfg.get("web_search") or {}
    if not (w.get("enabled") and str(w.get("api_key") or "").strip()):
        print("跳过：config.json 的 web_search 未启用或缺 api_key")
        return 2
    if args.topic_grade:
        w["topic_grade"] = True
    if not str(w.get("bocha_api_key") or "").strip():
        print("提示：未配置 bocha_api_key，第二路（W-10 博查兜底）不会触发")

    provs = list(_ws.province_official_map().keys())
    only = [x.strip() for x in str(args.only or "").split(",") if x.strip()]
    if only:
        provs = [p for p in provs if p in only]
    queries = list(FOUR) + ["%s 赋分政策" % p for p in provs]

    print("")
    print("联网 official 主题/归属探针（ADR-0081）")
    print("  查询 %d 条（四问 %d + 省级 %d）| 并发 %d | max_results=%s"
          % (len(queries), len(FOUR), len(provs), max(1, args.workers), w.get("max_results")))
    print("")

    rows = [None] * len(queries)

    def work(i):
        rows[i] = probe(queries[i], cfg)

    with ThreadPoolExecutor(max_workers=max(1, int(args.workers or 1))) as ex:
        list(ex.map(work, range(len(queries))))

    n_items = n_off = n_bad = n_empty = 0
    bad_lines = []
    for row in rows:
        if row is None:
            continue
        q, out, bad = row
        n_items += len(out)
        n_off += sum(1 for r in out if r.get("tier") == "official")
        n_bad += len(bad)
        if not out:
            n_empty += 1
        mark = "❌" if bad else ("空手 W-02" if not out else "✅")
        print("%s %s（%d 条，official %d）" % (mark, q, len(out),
                                             sum(1 for r in out if r.get("tier") == "official")))
        for r in out:
            print("    %-9s %-28s %-10s %s" % (r.get("tier") or "?", r.get("domain") or "?",
                                               (r.get("published") or "—")[:10],
                                               (r.get("title") or "")[:56]))
        for why, r in bad:
            bad_lines.append("%s | %s | %s | %s" % (q, why, r.get("domain"), r.get("title")))
            print("    ❌ %s | %s | %s" % (why, r.get("domain"), r.get("title")))

    print("")
    print("四问明细")
    for row in rows[:len(FOUR)]:
        if not row:
            continue
        q, out, bad = row
        print("  %s → %s条 / official %s / 违规 %d"
              % (q, len(out), sum(1 for r in out if r.get("tier") == "official"), len(bad)))
    ratio = (float(n_empty) / len(rows)) if rows else 0.0
    print("")
    print("汇总：查询 %d 条 | 结果 %d 条（official %d）| 违规 %d | 空手 %d 条（%.0f%%）"
          % (len(rows), n_items, n_off, n_bad, n_empty, ratio * 100))
    if bad_lines:
        print("违规明细：")
        for line in bad_lines:
            print("  - " + line)
        return 1
    if ratio > args.max_empty_ratio:
        print("空手率 %.0f%% 超过上限 %.0f%%：检索质量不达标（exit 4，非代码违规）"
              % (ratio * 100, args.max_empty_ratio * 100))
        return 4
    print("全部通过（无 official 错主题/外省院校站条目，空手率 %.0f%% 达标）" % (ratio * 100))
    return 0


if __name__ == "__main__":
    sys.exit(main())
