# -*- coding: utf-8 -*-
"""从 config.json 生成 config.example.json（去掉密钥、关闭真实调用）。

改完 config.json 里的专家词根 / 槽位后跑一次，保证模板与本地一致：

    python make_example.py
"""
import json
import os

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "config.json")
DST = os.path.join(ROOT, "config.example.json")

TIP = (
    "这是配置模板，不要在本文件填写密钥。首次运行会自动复制成 config.json，"
    "密钥只写在 config.json（已被 .gitignore 排除）。"
)


def main():
    if not os.path.exists(SRC):
        raise SystemExit("找不到 config.json")
    cfg = json.load(open(SRC, encoding="utf-8"))

    cfg["llm"]["api_key"] = ""
    cfg["llm"]["enabled"] = False
    if isinstance(cfg["llm"].get("fallback"), dict):
        cfg["llm"]["fallback"]["api_key"] = ""
    cfg["rag"]["enabled"] = False

    out = {"_comment": TIP}
    for k, v in cfg.items():
        if k != "_comment":
            out[k] = v

    with open(DST, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")  # 末尾留换行（code review 抓过缺行）
    print("已生成 %s（密钥已清空，llm/rag 已关闭）" % os.path.basename(DST))
    print("词根数量：%s" % {a["id"]: len(a["keywords"]) for a in out["routing"]["agents"]})


if __name__ == "__main__":
    main()
