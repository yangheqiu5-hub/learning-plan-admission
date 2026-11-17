# -*- coding: utf-8 -*-
"""把 261026 知识库的《职业分类大典》字典同步到本仓库 data/occupation/。

方向固定：261026（知识源）→ 261106（应用）。只复制白名单文件，不反向写。
用法：
    python tools/sync_occupation.py            # 同步
    python tools/sync_occupation.py --check    # 只比对，不写
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.environ.get("OCC_SOURCE") or r"D:/项目/261026/12_高考选科/知识库/职业字典"
DST = os.environ.get("OCC_DIR") or os.path.join(HERE, "data", "occupation")
REQUIRED = ["职业大典.jsonl", "别名表.json"]
OPTIONAL = ["集群.json", "major_map.json"]


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    if not os.path.isdir(SRC):
        print("ERROR: 知识源不存在：%s" % SRC)
        return 2
    os.makedirs(DST, exist_ok=True)
    rows, missing = [], []
    for name in REQUIRED + OPTIONAL:
        src = os.path.join(SRC, name)
        if not os.path.exists(src):
            if name in REQUIRED:
                missing.append(name)
            continue
        dst = os.path.join(DST, name)
        same = os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src) and sha256(src) == sha256(dst)
        if not args.check and not same:
            shutil.copyfile(src, dst)
        rows.append({"file": name, "bytes": os.path.getsize(src), "sha256": sha256(src)[:16],
                     "changed": not same})
    if missing:
        print("ERROR: 缺少必需文件：%s" % "、".join(missing))
        return 2
    jobs = 0
    p = os.path.join(DST, "职业大典.jsonl")
    if os.path.exists(p):
        with io.open(p, encoding="utf-8") as f:
            jobs = sum(1 for line in f if line.strip())
    meta = {"synced_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": SRC,
            "jobs": jobs, "files": rows, "mode": "check" if args.check else "copy"}
    if not args.check:
        with io.open(os.path.join(DST, "_sync.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps(meta, ensure_ascii=False, indent=1))
    changed = [r["file"] for r in rows if r["changed"]]
    print("[occupation] 源=%s" % SRC)
    print("[occupation] 目标=%s" % DST)
    print("[occupation] 职业=%d 文件=%s%s" % (
        jobs, "、".join(r["file"] for r in rows), ("，变更：" + "、".join(changed)) if changed else "，无变更"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
