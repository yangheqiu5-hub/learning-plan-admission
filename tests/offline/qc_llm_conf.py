# -*- coding: utf-8 -*-
"""模型配置体检：思考模型必须关 thinking、判定/挑证要有足够 max_tokens（ADR-0043）。

背景：deepseek-flash 这类思考模型会先花 token 思考，再写正文。配置里没写
thinking=disabled 时，max_tokens 被思考吃光 → 正文半截或整段为空（2026-12-01
线上出现过 0 字回答），挑证 JSON 也会被截断后回退规则序。

用法：
    python qc_llm_conf.py           # 体检 config.json；不存在则退到 config.example.json
    python qc_llm_conf.py --path config.example.json
    python qc_llm_conf.py --json    # 只打印结论 JSON

口径：
- 只有「模型名疑似思考模型」才要求 thinking；名字不像的不强求（别的厂商可能报错）。
- 疑似名单：deepseek / reasoner / qwq / o1 / o3 / r1。
- 关掉的段（enabled=false）不参与判定，避免模板文件误报。
- max_tokens 阈值来自实测与既定约定：挑证/文件挑选 ≥1000（700 实测会截断），
  判定 ≥1600（AGENTS.md 铁律），正文 ≥3000。
- 只读配置，不写盘、不发网络请求，可离线跑。
"""
import argparse
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
THINK_MODELS = ("deepseek", "reasoner", "qwq", "o1", "o3", "r1")

FAIL = []
PASS = []


def ok(name, detail=""):
    PASS.append(name)
    print("✅ %s%s" % (name, ("  ← " + detail) if detail else ""))


def bad(name, detail=""):
    FAIL.append((name, detail))
    print("❌ %s%s" % (name, ("  ← " + detail) if detail else ""))


def is_thinking_model(model):
    m = str(model or "").lower()
    return any(k in m for k in THINK_MODELS)


def sections(cfg):
    """返回 (标签, 配置段) 列表：所有带 model 的段都算。"""
    out = []

    def walk(o, path):
        if isinstance(o, dict):
            if isinstance(o.get("model"), str):
                out.append((path or "<root>", o))
            for k, v in o.items():
                walk(v, path + "." + k if path else k)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, "%s[%d]" % (path, i))

    walk(cfg, "")
    return out


def check_thinking(secs):
    hit = False
    for label, sec in secs:
        model = sec.get("model")
        if not is_thinking_model(model):
            continue
        hit = True
        if sec.get("enabled") is False:
            ok("%s 段已关闭，跳过 thinking 判定" % label, "model=%s" % model)
            continue
        if str(sec.get("thinking") or "").lower() == "disabled":
            ok("%s 段 thinking=disabled" % label, "model=%s" % model)
        else:
            bad("%s 段是思考模型但没关 thinking" % label,
                "model=%s thinking=%r → 正文/JSON 会被思考吃掉" % (model, sec.get("thinking")))
    if not hit:
        bad("配置里没有任何思考模型段", "若整体换了非思考模型，请同步更新本脚本的疑似名单")
    return hit


def tokens_of(cfg, path, default=None):
    cur = cfg
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur.get("max_tokens", default) if isinstance(cur, dict) else default


def check_tokens(cfg, secs):
    rules = [
        ("rag.pick", 1000, "挑证 JSON（700 实测截断）"),
        ("rag.file_select.llm", 1000, "文件挑选 JSON"),
        ("intent.llm", 1600, "判定（AGENTS.md 铁律 ≥1600）"),
        ("llm", 3000, "正文"),
    ]
    for path, floor, why in rules:
        sec = cfg
        for part in path.split("."):
            sec = (sec or {}).get(part) if isinstance(sec, dict) else None
        if not isinstance(sec, dict):
            ok("%s 未配置，跳过 max_tokens 判定" % path)
            continue
        if sec.get("enabled") is False:
            ok("%s 已关闭，跳过 max_tokens 判定" % path)
            continue
        mt = sec.get("max_tokens")
        if isinstance(mt, int) and mt >= floor:
            ok("%s max_tokens=%d ≥ %d" % (path, mt, floor), why)
        else:
            bad("%s max_tokens 过小" % path, "实际 %r，应 ≥ %d（%s）" % (mt, floor, why))


def check_fallback_mirror(cfg):
    llm = cfg.get("llm") or {}
    fb = llm.get("fallback") or {}
    if fb.get("enabled") is False or not fb.get("model"):
        ok("备用模型未启用，跳过镜像判定")
        return
    main, back = llm.get("model"), fb.get("model")
    if is_thinking_model(back) and str(fb.get("thinking") or "").lower() != "disabled":
        bad("备用模型是思考模型但没关 thinking", "model=%s → 主模型失败切备用时照样空回答" % back)
    else:
        ok("备用模型 thinking 口径正确", "main=%s fallback=%s" % (main, back))


def check_example_secrets(path, cfg):
    if not path.endswith("config.example.json"):
        ok("非模板文件，跳过密钥清空判定")
        return
    leaks = []
    for label, sec in sections(cfg):
        if str(sec.get("api_key") or "").strip():
            leaks.append(label)
    if leaks:
        bad("模板里残留 api_key", "、".join(leaks) + " → 禁止提交/外发")
    else:
        ok("模板 api_key 全空")


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    path = args.path or os.path.join(ROOT, "config.json")
    if not os.path.exists(path):
        path = os.path.join(ROOT, "config.example.json")
        print("（config.json 不存在，体检模板 config.example.json）")
    try:
        cfg = load(path)
    except Exception as exc:
        print("❌ 配置读不出来：%s（%s）" % (path, exc))
        return 1
    print("体检对象：%s" % path)
    secs = sections(cfg)
    print("带 model 的配置段：%s" % "、".join(l for l, _ in secs))
    check_thinking(secs)
    check_tokens(cfg, secs)
    check_fallback_mirror(cfg)
    check_example_secrets(path, cfg)
    print()
    print("通过 %d 项，失败 %d 项" % (len(PASS), len(FAIL)))
    if args.json:
        print(json.dumps({"pass": len(PASS), "fail": len(FAIL)}, ensure_ascii=False))
    for name, detail in FAIL:
        print(" - %s：%s" % (name, detail))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
