# -*- coding: utf-8 -*-
"""字数回归（R6 放开后改口径）：只记录不判定 + 注水/复述检测。

用法（服务需先启动）：
    python qc_length_check.py "问题1" "问题2"

每题跑完整 prepare → chat/stream，打印总字数、每节字数与注水检测命中；
末尾给全量字数分布（中位数 / P90）与注水率、复述率。不再按 min_chars /
max_chars 区间判失败——区间只是参考值（v9 §9）。
"""
import json
import re
import sys
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = "http://127.0.0.1:8777"

# 「如需了解更多」类套话（R6 禁注水清单，spec §9）
BOILERPLATE = (
    "如需了解更多", "如需进一步了解", "如需更多", "如有更多问题", "如有疑问",
    "如果还有其他问题", "还有什么想问", "还有什么问题", "欢迎随时", "欢迎咨询",
    "希望对您有帮助", "希望以上", "综上所述", "总而言之", "总的来说",
)


def post(path, payload):
    req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=180)


def _norm(s):
    """去空白与标点，只留实词字符（复述/重复检测用）。"""
    return re.sub(r"[\s，。？！、；：,.?!;:「」『』（）()\[\]【】<>《》…—·~]+", "", s or "")


def _blocks(text):
    """把回答切成段：## 标题带其后正文为一段，空行分段。"""
    blocks, buf = [], []
    for line in (text or "").splitlines():
        if line.startswith("## "):
            if buf:
                blocks.append("\n".join(buf))
            buf = [line]
        elif not line.strip():
            if buf:
                blocks.append("\n".join(buf))
                buf = []
        else:
            buf.append(line)
    if buf:
        blocks.append("\n".join(buf))
    return blocks


def detect_echo(question, text):
    """复述问题句：整句问题（或任一 ≥8 字的子句）原文出现在答案里。

    只查长片段：答案里出现「香港大学」这种对象名是正常引用，
    把「内地高考报香港大学」整句搬进答案才是复述。
    """
    a = _norm(text)
    if not a:
        return None
    cands = [_norm(question)]
    cands += [_norm(p) for p in re.split(r"[，,？?！!；;\n]+", question or "")]
    for c in cands:
        if len(c) >= 8 and c in a:
            return c
    return None


def detect_boilerplate(text):
    return [p for p in BOILERPLATE if p in (text or "")]


def _bigrams(s):
    return set(s[i:i + 2] for i in range(len(s) - 1))


def detect_repeat_paras(text, sim=0.6, min_len=40):
    """连续两段同义重复：相邻两段规范化后字符二元组 Jaccard ≥ sim 记一笔。

    段长 ≥40 字才比：短列表项（剂量、复查点）用词本来就重叠，不靠这个抓。
    """
    blocks = _blocks(text)
    hits = []
    for i in range(1, len(blocks)):
        a, b = _norm(blocks[i - 1]), _norm(blocks[i])
        if len(a) < min_len or len(b) < min_len:
            continue
        ga, gb = _bigrams(a), _bigrams(b)
        if not ga or not gb:
            continue
        j = len(ga & gb) / float(len(ga | gb))
        if j >= sim:
            hits.append((i, j, blocks[i - 1][:24].replace("\n", " "),
                         blocks[i][:24].replace("\n", " ")))
    return hits


def pct(vals, p):
    """最近秩百分位：P90 在 3 题时就是最长那题，只作记录。"""
    if not vals:
        return "-"
    s = sorted(vals)
    return s[max(0, min(len(s) - 1, -(-len(s) * p // 100) - 1))]


def main():
    profile = json.load(open("data/profile.json", encoding="utf-8"))
    questions = sys.argv[1:] or ["内地高考报香港大学，有什么好的途径吗，学费贵吗"]

    rows = []
    for q in questions:
        prep = json.load(post("/api/prepare", {"question": q, "profile": profile}))
        form = prep.get("form") or {}
        extra = {f["key"]: (f.get("rec") or (f.get("options") or [""])[0]) for f in form.get("fields") or []}
        body = {
            "question": q, "agent_id": prep["agent"]["id"], "slots": prep["slots"],
            "evidence": prep["evidence"], "gate": prep["gate"], "kind": prep["kind"],
            "profile": profile,
        }
        if extra:
            prep = json.load(post("/api/prepare", {"question": q, "profile": profile, "extra_slots": extra}))
            body["slots"] = prep["slots"]
        resp = post("/api/chat/stream", body)
        text = ""
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            try:
                obj = json.loads(line[5:].strip())
            except Exception:
                continue
            if obj.get("t"):
                text += obj["t"]
        text = text.strip()

        echo = detect_echo(q, text)
        boiler = detect_boilerplate(text)
        repeats = detect_repeat_paras(text)
        rows.append({"q": q, "chars": len(text), "echo": echo, "boiler": boiler,
                     "repeats": repeats})

        print("\n" + "=" * 70)
        print("Q:", q, "| 类型:", prep["intent"]["id"], "| 追问:", len(extra), "条")
        print("总字数:", len(text), "（只记录，不判定）")
        for part in re.split(r"(?m)^## ", text)[1:]:
            title, _, body_txt = part.partition("\n")
            print("   %-14s %d字" % (title.strip()[:14], len(body_txt)))
        if echo:
            print("  [注水] 复述问题句：「%s」" % echo)
        for p in boiler:
            print("  [注水] 套话：「%s」" % p)
        for i, j, prev, cur in repeats:
            print("  [注水] 第 %d-%d 段同义重复（相似度 %.2f）：「%s…」/「%s…」" % (i, i + 1, j, prev, cur))
        if not (echo or boiler or repeats):
            print("  注水检测：未命中")
        print(text[:1200])

    print("\n" + "=" * 70)
    lens = [r["chars"] for r in rows]
    print("字数分布（只记录，不判定）：题数 %d | 中位数 %s | P90 %s | 区间 %d—%d"
          % (len(lens), pct(lens, 50), pct(lens, 90), min(lens), max(lens)))
    pad = [r for r in rows if r["echo"] or r["boiler"] or r["repeats"]]
    ech = [r for r in rows if r["echo"]]
    print("注水率：%d/%d（%.0f%%）| 复述率：%d/%d（%.0f%%）"
          % (len(pad), len(rows), 100.0 * len(pad) / max(1, len(rows)),
             len(ech), len(rows), 100.0 * len(ech) / max(1, len(rows))))


if __name__ == "__main__":
    main()
