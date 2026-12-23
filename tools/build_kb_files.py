# -*- coding: utf-8 -*-
"""生成文件级清单表（F1）：doc/ruku 下每份 .md -> 一行 JSON。

只做确定性解析，不调用任何模型、不读索引、不依赖桥接进程：
    file/rel/cat/doc/title/path/scope/keys/heads/body_keys/core/chunks/doc_id/cred/src/year

用法（应用 venv 即可，纯标准库）：
    python tools/build_kb_files.py            # 写 data/kb_files.jsonl
    python tools/build_kb_files.py --check    # 只比对（目录表 vs 索引 /health），不写
    python tools/build_kb_files.py --ruku D:/项目/261106/doc/ruku --out data/kb_files.jsonl

前置（仅 --check）：桥接 http://127.0.0.1:7871 就绪（/health 的 sources 是索引里的
文件全名）。--check 通过标准：rows 与语料一致、missing_in_index=[]、missing_in_catalog=[]；
不一致就退出码 1 —— 说明 doc/ruku 与索引漂移，先修入库再谈检索实验。

字段口径：
  cat     C 选科 / P 规划 / D 大典 / I 集成电路，规则与桥接 doc_category 一致
          （大典- 前缀= D，集成电路- = I，NN-NNN_ = C，其余 P；路径第一段兜底），
          因为应用侧把该字段直接当挑证的类目用。
  rel     相对 doc/ruku 的路径（/ 分隔），供 kb_scope.json 的 glob 过滤。
  heads   文件里各级标题（# 开头）拼成 | 分隔串：小标题往往就是主题名
          （「7.2 幼儿园如何择园」），比正文更干净、比文件名更细。
  body_keys  正文关键词（确定性 tf-idf 2-gram）：排除 > 头与 # 标题后切 2-gram，
          取「df≤max(8, total*0.10) 且 tf≥2」的候选按 tf*(1+ln(total/df))
          降序留 12 个。df 上限随语料规模缩放（2026-12-21 修：原绝对 df≤8 是
          285 篇时代的阈值，1043 篇下「校额到校」df=59 被整词丢掉）。
          存在的意义：像「校额到校」这种只在正文表格里出现的主题，title/keys
          完全对不上，靠它才能把文件选进短名单（2026-11-20 实测：07-体制内
          升学路径的标题与 keys 都不含「校额到校」）。
  core    file 出现在 data/kb_core.json 任一值里 -> true。
  chunks  固定 -1：桥接不提供单文件块数，本实验不用它做判断。
"""
import argparse
import json
import os
import re
import sys
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DEFAULT_RUKU = os.environ.get("KB_RUKU_DIR") or os.path.join(os.path.dirname(ROOT), "doc", "ruku")
DEFAULT_OUT = os.path.join(ROOT, "data", "kb_files.jsonl")
HEALTH_URL = os.environ.get("BRIDGE_HEALTH") or "http://127.0.0.1:7871/health"

FIELDS = ("file", "rel", "cat", "doc", "title", "path", "scope", "keys",
          "heads", "body_keys", "core", "chunks", "doc_id", "cred", "src", "year",
          "region", "system_mode", "audience", "source_tier", "source_relation",
          "display_scope")

# 桥接的类目规则（rag_bridge.py:doc_category）：文件名说了算，与路径无关
_CATEGORY_PREFIXES = (("大典-", "D"), ("集成电路-", "I"))
_CATEGORY_C_RE = re.compile(r"^\d\d-\d\d\d_")
_SEG_CATEGORY = {"选科": "C", "规划": "P", "职业": "D"}
_HEADER_KEYS = {"路径": "path", "适用范围": "scope", "可信度": "cred", "来源": "src",
               "检索词": "terms"}
# 「> 检索词：」是问题侧触发词（2026-12-10，ADR-0073 收口配套）：keys 只从标题切，
# 决策工具类文件（误区速查/自评表/自查清单）的标题对不上「怎么办/纠结/先看哪个」
# 这类问法——规则短名单第一段就把它们筛掉，第二段 LLM 再聪明也无米下锅
# （2.4 实测：「选科时特别纠结怎么办」短名单 20 份全是政策文件）。
# 检索词是人工判断（定律三：领域知识进表不进代码），只加在对症文件头部；
# 一行多个词用半角 | 分隔（全角 ｜ 是头部标注的分隔符，语义不同）。
_KEY_SPLIT = re.compile(r"[_（）()、，,：:\s]+")
_YEAR_RE = re.compile(r"20\d{2}")
_DOC_RE = re.compile(r"^(\d\d)")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
# 纯功能字组成的 2-gram 不进关键词（df 过滤已经能挡掉大部分，这里是兜底）——
# 停用词表与检索侧 layers/file_catalog.py 单点共享（code-review 2026-11-23：
# 两份手工维护已漂移，build 侧曾少「什么怎」）；ROOT 已进 sys.path 可直接 import
from layers.file_catalog import _STOP_CHARS  # noqa: E402
BODY_KEYS_N = 12
# df 上限：原 BODY_KEYS_MAX_DF=8 是 285 篇语料的绝对阈值（约 2.8%）；语料涨到
# 1043 篇后「校额到校」df=59、「注意力」df=9 全被滤掉。改为按总行数取比例，
# 小语料仍保底 8，超高频词（孩子 df=228 / 学习 179 / 升学 202）仍会被滤掉。
BODY_KEYS_MAX_DF_RATIO = 0.10
BODY_KEYS_MAX_DF_MIN = 8
BODY_KEYS_MIN_TF = 2


def _max_df(total):
    """body_keys 的 df 上限：随语料规模缩放，至少 8。"""
    return max(BODY_KEYS_MAX_DF_MIN, int((total or 0) * BODY_KEYS_MAX_DF_RATIO))


def category_of(file_name, rel):
    """文件名 -> 类目；文件名规则不中时按相对路径第一段兜底，最后 P。"""
    n = str(file_name or "")
    for prefix, cat in _CATEGORY_PREFIXES:
        if n.startswith(prefix):
            return cat
    if _CATEGORY_C_RE.match(n):
        return "C"
    seg = str(rel or "").split("/")[0]
    return _SEG_CATEGORY.get(seg, "P")


def parse_header(text):
    """读前 80 行，抽 > 路径/适用范围/可信度/来源/检索词 标注。

    同一行里可用 ｜ 续接多个标注（「> 路径：… ｜ 适用范围：北京」）；键名后
    允许括号说明（「来源（逐条核实）：…」）。缺什么写空串，不猜。
    检索词一行多个词用半角 | 分隔（全角 ｜ 是标注间的分隔符，不能复用）。
    """
    out = {"path": "", "scope": "", "cred": "", "src": "", "terms": ""}
    for line in str(text or "").splitlines()[:80]:
        if not line.startswith(">"):
            continue
        body = line.lstrip(">").strip()
        for key, field in _HEADER_KEYS.items():
            if out[field]:
                continue
            m = re.search(key + r"(?:（[^）]*）)?[:：]\s*([^｜]+)", body)
            if m:
                out[field] = m.group(1).strip()
    return out


def classify_source(name, title, scope, cred):
    """ADR-0100 来源/制度标注（确定性、只标注不删数据；旧字段口径不变）。

    system_mode: 3+3 / 3+1+2 / general / ''（无法判定）。
    家长课按讲拆：第 5 讲 3+1+2、第 6 讲 3+3，其余 general；
    非培训文件先看文件名/标题里的制度字样，否则由适用范围（省）推。
    """
    from core.child import PROVINCE_SEQ, province_mode

    scope = str(scope or "").strip()
    name = str(name or "")
    title = str(title or "")
    training = ("家长课" in scope or "授课版" in name or "家长课" in name
                or "授课版" in title)
    region = ""
    first = scope.split("/", 1)[0].strip()
    if scope.startswith("全国"):
        region = "全国"
    else:
        for p in PROVINCE_SEQ:
            if first.startswith(p):
                region = p
                break
    if training:
        m = re.search(r"第\s*(\d{1,2})\s*讲", name + " " + title)
        lecture = int(m.group(1)) if m else 0
        mode = "3+1+2" if lecture == 5 else ("3+3" if lecture == 6 else "general")
        return {"region": region or "全国", "system_mode": mode,
                "audience": "家长培训", "source_tier": "non_official_training",
                "source_relation": "general_training",
                "display_scope": "通用培训资料（非官方）"}
    blob = name + " " + title
    if "3+1+2" in blob:
        mode = "3+1+2"
    elif any(w in blob for w in ("3+3", "6选3", "7选3", "六选三", "七选三")):
        mode = "3+3"
    elif region == "全国":
        mode = "general"
    elif region:
        mode = province_mode(region) or "general"
    else:
        mode = ""
    cred_s = str(cred or "")
    if "官方" in cred_s:
        tier, relation = "official", "official"
    elif "经验" in cred_s:
        tier, relation = "experience", "reference"
    else:
        tier, relation = "unknown", "reference"
    return {"region": region, "system_mode": mode, "audience": "通用",
            "source_tier": tier, "source_relation": relation,
            "display_scope": scope}


def make_keys(title):
    """标题切成关键词：去分隔符、长度 ≥2、去重、最多 8 个，| 连接。"""
    out, seen = [], set()
    for w in _KEY_SPLIT.split(str(title or "")):
        w = w.strip()
        if len(w) < 2 or w in seen:
            continue
        seen.add(w)
        out.append(w)
        if len(out) >= 8:
            break
    return "|".join(out)


def load_cores():
    """data/kb_core.json 里所有文件名的 basename 集合（core=true 判定）。"""
    path = os.path.join(ROOT, "data", "kb_core.json")
    try:
        with open(path, encoding="utf-8") as f:
            decl = json.load(f)
    except (OSError, ValueError) as exc:
        print("⚠️  kb_core.json 读取失败（core 一律 false）：%s" % exc)
        return set()
    out = set()
    for v in (decl or {}).values():
        for x in (v if isinstance(v, list) else []):
            if isinstance(x, str) and x.strip():
                out.add(x.strip().replace("\\", "/").rsplit("/", 1)[-1])
    return out


def make_heads(text, limit=20):
    """各级标题（# 开头）-> | 分隔串；空标题跳过，最多 limit 条。"""
    out = []
    for line in str(text or "").splitlines():
        s = line.strip()
        if not s.startswith("#"):
            continue
        h = s.lstrip("#").strip()
        if len(h) < 2:
            continue
        out.append(h)
        if len(out) >= limit:
            break
    return "|".join(out)


def body_grams(text):
    """正文 2-gram 词频（排除 > 头与 # 标题，纯功能字组合丢弃）。"""
    keep = []
    for line in str(text or "").splitlines():
        s = line.strip()
        if not s or s.startswith(">") or s.startswith("#"):
            continue
        keep.append(s)
    body = "\n".join(keep)
    tf = {}
    for run in _CJK_RE.findall(body):
        for i in range(len(run) - 1):
            g = run[i:i + 2]
            if g[0] in _STOP_CHARS and g[1] in _STOP_CHARS:
                continue
            tf[g] = tf.get(g, 0) + 1
    return tf


def pick_body_keys(tf, df, total):
    """tf-idf 取关键词：df≤max(8,total*0.10) 且 tf≥2，按 tf*(1+ln(N/df)) 降序留 N 个。"""
    import math
    cap = _max_df(total)
    cand = []
    for g, n in tf.items():
        d = df.get(g) or 1
        if d > cap or n < BODY_KEYS_MIN_TF:
            continue
        cand.append((n * (1.0 + math.log(float(total) / d)), g))
    cand.sort(key=lambda x: (-x[0], x[1]))
    return "|".join([g for _sc, g in cand[:BODY_KEYS_N]])


def build_rows(ruku):
    """扫 doc/ruku/**/*.md，按字段口径生成行（顺序按 rel 稳定排序）。

    body_keys 需要全库 df 才能算 tf-idf，所以两遍：第一遍收行 + 词频，
    第二遍按 df 出关键词（不落任何中间文件，千份语料秒级内）。
    """
    cores = load_cores()
    rels = []
    for dirpath, _dirs, names in os.walk(ruku):
        for n in names:
            if n.lower().endswith(".md"):
                rels.append(os.path.relpath(os.path.join(dirpath, n), ruku).replace("\\", "/"))
    rels.sort()
    rows, tfs = [], []
    df = {}
    for rel in rels:
        name = rel.rsplit("/", 1)[-1]
        stem = name[:-3] if name.lower().endswith(".md") else name
        try:
            with open(os.path.join(ruku, rel), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as exc:
            print("⚠️  读取失败，按空文件解析：%s（%s）" % (rel, exc))
            text = ""
        hdr = parse_header(text)
        title = stem.split("_", 1)[1] if "_" in stem else stem
        m_doc = _DOC_RE.match(stem)
        year = ""
        for src in (hdr["src"], title, hdr["path"]):
            m = _YEAR_RE.search(src or "")
            if m:
                year = m.group(0)
                break
        tf = body_grams(text)
        for g in tf:
            df[g] = df.get(g, 0) + 1
        tfs.append(tf)
        extra = classify_source(name, title, hdr["scope"], hdr["cred"])
        rows.append({
            "file": name,
            "rel": rel,
            "cat": category_of(name, rel),
            "doc": m_doc.group(1) if m_doc else "",
            "title": title,
            "path": hdr["path"],
            "scope": hdr["scope"],
            "keys": "|".join(x for x in (make_keys(title), hdr["terms"]) if x),
            "heads": make_heads(text),
            "body_keys": "",
            "core": name in cores,
            "chunks": -1,
            "doc_id": "",
            "cred": hdr["cred"],
            "src": hdr["src"],
            "year": year,
            "region": extra["region"],
            "system_mode": extra["system_mode"],
            "audience": extra["audience"],
            "source_tier": extra["source_tier"],
            "source_relation": extra["source_relation"],
            "display_scope": extra["display_scope"],
        })
    for row, tf in zip(rows, tfs):
        row["body_keys"] = pick_body_keys(tf, df, len(rows))
    return rows


def write_jsonl(rows, out):
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps({k: r[k] for k in FIELDS}, ensure_ascii=False) + "\n")
    os.replace(tmp, out)
    print("已写入：%s（rows=%d）" % (out, len(rows)))


def read_jsonl(out):
    rows = []
    with open(out, encoding="utf-8") as f:
        for i, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                print("❌ 第 %d 行不是合法 JSON：%s" % (i, exc))
    return rows


def fetch_index_sources(url=HEALTH_URL):
    """桥接 /health 的 sources（索引里的文件全名）；失败返回 None。"""
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=10) as resp:
            decl = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception as exc:
        print("❌ /health 读取失败（%s）：%s" % (url, exc))
        return None
    return [str(x) for x in (decl.get("sources") or []) if x]


def check(out, url=HEALTH_URL):
    """比对目录表与索引：file 唯一、必填字段在、两侧名单一致。返回退出码。"""
    if not os.path.exists(out):
        print("❌ 目录表不存在：%s（先不带 --check 跑一次）" % out)
        return 1
    rows = read_jsonl(out)
    files = [r.get("file") or "" for r in rows]
    missing_fields = [r.get("file") or "?" for r in rows
                      if any(k not in r for k in ("file", "rel", "cat", "title")) or not r.get("file")]
    dup = sorted({f for f in files if files.count(f) > 1})
    sources = fetch_index_sources(url)
    idx = {s.replace("\\", "/").rsplit("/", 1)[-1] for s in (sources or [])}
    missing_in_index = sorted(set(files) - idx) if sources is not None else ["（/health 不可用，未比对）"]
    missing_in_catalog = sorted(idx - set(files)) if sources is not None else []
    print("rows=%d" % len(rows))
    print("missing_in_index=%s" % missing_in_index)
    print("missing_in_catalog=%s" % missing_in_catalog)
    print("dup_files=%s" % dup)
    print("bad_rows=%s" % missing_fields)
    bad = bool(dup or missing_fields or missing_in_index or missing_in_catalog)
    print("结果：%s" % ("❌ 不一致" if bad else "✅ 一致"))
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成/校验文件级清单表 data/kb_files.jsonl")
    ap.add_argument("--ruku", default=DEFAULT_RUKU, help="语料根目录（默认 doc/ruku）")
    ap.add_argument("--out", default=DEFAULT_OUT, help="输出 jsonl（默认 data/kb_files.jsonl）")
    ap.add_argument("--check", action="store_true", help="只比对，不写")
    ap.add_argument("--health", default=HEALTH_URL, help="桥接 /health 地址（--check 用）")
    args = ap.parse_args(argv)
    if args.check:
        return check(args.out, args.health)
    if not os.path.isdir(args.ruku):
        print("❌ 语料目录不存在：%s" % args.ruku)
        return 1
    rows = build_rows(args.ruku)
    write_jsonl(rows, args.out)
    cats = {}
    for r in rows:
        cats[r["cat"]] = cats.get(r["cat"], 0) + 1
    print("类目分布：%s | core=%d" % (json.dumps(cats, ensure_ascii=False, sort_keys=True),
                                  sum(1 for r in rows if r["core"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
