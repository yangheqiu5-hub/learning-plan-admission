# -*- coding: utf-8 -*-
"""qc_config_check.py —— 配置与模板的离线自检（P2-24，ADR-0043）。

测什么：
    1. 热重载：load_config 每次读盘，改配置下一次生效；
    2. 坏配置 E-12：有上次成功配置时沿用、不抛；从未成功过时照常抛；
    3. 递归清空密钥：scrub_keys 清掉任意嵌套层级的 api_key；
    4. 模板默认关：config.example.json 的实验开关全关、分享/隧道相关字段回落安全值、
       api_key/serper_api_key 全空。

thinking/token/fallback 口径由 qc_llm_conf.py 覆盖，本脚本不重复。

用法：
    python .venv/Scripts/python.exe tests/offline/qc_config_check.py
口径：任何一条 ❌ 都 exit 1。
"""
import json
import os
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import core.config as appconfig  # noqa: E402
import make_example as ME        # noqa: E402

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    if cond:
        print("  ✅ %s" % name)
    else:
        FAIL += 1
        print("  ❌ %s%s" % (name, ("：" + str(detail)) if detail else ""))


def write_json(path, obj):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def main():
    print("[1] 热重载：每次 load_config 都读盘")
    tmp = tempfile.mkdtemp(prefix="qc_conf_")
    p = os.path.join(tmp, "config.json")
    old_path, old_last = appconfig.CONFIG_PATH, appconfig._LAST_GOOD["cfg"]
    try:
        write_json(p, {"app": {"port": 1111}})
        appconfig.CONFIG_PATH = p
        appconfig._LAST_GOOD["cfg"] = None
        check("首次读到 port=1111", appconfig.load_config()["app"]["port"] == 1111)
        write_json(p, {"app": {"port": 2222}})
        check("改盘后下一次读到 port=2222（热重载）",
              appconfig.load_config()["app"]["port"] == 2222)

        print("\n[2] 坏配置 E-12")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{ 坏 JSON")
        try:
            cfg = appconfig.load_config()
            check("有上次成功配置 → 沿用 port=2222、不抛",
                  cfg.get("app", {}).get("port") == 2222, cfg.get("app"))
        except Exception as e:
            check("有上次成功配置 → 沿用旧配置、不抛", False, e)
        appconfig._LAST_GOOD["cfg"] = None
        try:
            appconfig.load_config()
            check("从未成功过 → 坏配置照常抛错（不让空配置静默跑）", False, "没有抛错")
        except Exception:
            check("从未成功过 → 坏配置照常抛错（不让空配置静默跑）", True)

        print("\n[3] 递归清空密钥（scrub_keys）")
        obj = {"api_key": "sk-top", "llm": {"api_key": "sk-llm", "model": "m"},
               "rag": {"pick": {"api_key": "sk-pick"},
                       "file_select": {"llm": {"api_key": "sk-fs"}}},
               "web_search": {"api_key": "sk-ws", "serper_api_key": "sk-serper"}}
        ME.scrub_keys(obj)
        check("顶层 api_key 清空", obj["api_key"] == "")
        check("llm.api_key 清空", obj["llm"]["api_key"] == "")
        check("rag.pick.api_key 清空", obj["rag"]["pick"]["api_key"] == "")
        check("rag.file_select.llm.api_key 清空", obj["rag"]["file_select"]["llm"]["api_key"] == "")
        check("非 api_key 字段不动", obj["llm"]["model"] == "m")
    finally:
        appconfig.CONFIG_PATH = old_path
        appconfig._LAST_GOOD["cfg"] = old_last
        try:
            os.remove(p)
        except OSError:
            pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass

    print("\n[4] 模板默认关（config.example.json）")
    ex = json.load(open(os.path.join(ROOT, "config.example.json"), encoding="utf-8"))
    rag = ex.get("rag") or {}
    check("rag.pick.enabled=False", (rag.get("pick") or {}).get("enabled") is False)
    check("rag.category_recall.enabled=False",
          (rag.get("category_recall") or {}).get("enabled") is False)
    check("rag.file_select 两段都关",
          (rag.get("file_select") or {}).get("enabled") is False
          and ((rag.get("file_select") or {}).get("llm") or {}).get("enabled") is False)
    check("rag.evidence.digest_k=0", (rag.get("evidence") or {}).get("digest_k") == 0)
    check("rag.type_backfill=False", rag.get("type_backfill") is False)
    ws = ex.get("web_search") or {}
    off_keys = ("enabled", "official_first", "on_answer_no", "on_answer_partial",
                "on_entity_gap", "on_province_gap", "on_pick_rule")
    bad = [k for k in off_keys if ws.get(k) is not False]
    check("web_search 实验开关全关", not bad, bad)
    app = ex.get("app") or {}
    check("模板 host=127.0.0.1 / share_pin 空 / auth_mode=pin / 代理头空",
          app.get("host") == "127.0.0.1" and app.get("share_pin") == ""
          and app.get("auth_mode") == "pin" and app.get("trusted_proxy_header") == "",
          {k: app.get(k) for k in ("host", "share_pin", "auth_mode", "trusted_proxy_header")})

    leaks = []

    def walk(o, path=""):
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("api_key", "serper_api_key") and str(v or "").strip():
                    leaks.append(path + "." + k)
                walk(v, path + "." + k if path else k)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, "%s[%d]" % (path, i))

    walk(ex)
    check("模板密钥全空（api_key/serper_api_key 递归扫描）", not leaks, leaks)

    print("")
    if FAIL:
        print("❌ %d 项未过" % FAIL)
        return 1
    print("✅ 配置与模板口径全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
