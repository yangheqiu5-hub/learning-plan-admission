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

# 本机差异不进模板：worktree 试验田端口（8779）与主仓（8777）不同，
# 全量快照会把试验田端口带回模板（ticket 02 实施时实测踩过）。在此回填模板口径。
TEMPLATE_OVERRIDE = {"app": {"port": 8777}}


def keep_notes(cfg, template):
    """_note 是给人看的注释：本机改短/改写不该回传模板——模板已有时保留模板现值。"""
    if not isinstance(template, dict) or not isinstance(cfg, dict):
        return
    for k in list(cfg):
        if k == "_note" and k in template:
            cfg[k] = template[k]
        else:
            keep_notes(cfg[k], template.get(k))


def scrub_keys(obj):
    """递归清空所有名为 api_key 的字段（任意嵌套层级）。

    原来只清顶层 llm / intent.llm / web_search：`rag.pick.api_key` 与
    `rag.file_select.llm.api_key` 一直漏在模板里，2026-11-24 实测把真实 key
    写进了 config.example.json。改为全树扫描，新增配置段也不会再漏。
    """
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "api_key":
                obj[k] = ""
            else:
                scrub_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            scrub_keys(v)


def main():
    if not os.path.exists(SRC):
        raise SystemExit("找不到 config.json")
    cfg = json.load(open(SRC, encoding="utf-8"))

    scrub_keys(cfg)
    cfg["llm"]["enabled"] = False
    cfg["rag"]["enabled"] = False
    # 实验开关模板必须是关闭态（v9 §4/§13「全部开关默认关」）：本机实验开着，
    # 不自动置关的话每次同步都会把 true 带回模板（ticket 04 实施时实测踩过）。
    for _key in ("pick", "category_recall", "file_select"):
        if isinstance(cfg["rag"].get(_key), dict):
            cfg["rag"][_key]["enabled"] = False
    # 两段式第二段的嵌套开关同款：入口闸已关，但模板口径保持纯关态
    if isinstance((cfg["rag"].get("file_select") or {}).get("llm"), dict):
        cfg["rag"]["file_select"]["llm"]["enabled"] = False
    # R3 摘要区同款（ticket 05）：digest_k 是实验开关（0=关，代码缺省），
    # 模板带回默认关；digest_clip 是裁剪长度（非开关），保留现值即可。
    if isinstance(cfg["rag"].get("evidence"), dict):
        cfg["rag"]["evidence"]["digest_k"] = 0
    # chunk 级类型补位（chunk-types 计划）：同属实验开关，模板恒关。
    cfg["rag"]["type_backfill"] = False
    # lan-share 01/02 模板口径：host 默认只听本机（分享机设 0.0.0.0 属本机差异，
    # 不进模板）；share_pin 是内网分享口令，与 api_key 同级敏感，永不进模板。
    _app = cfg.setdefault("app", {})
    _app["host"] = "127.0.0.1"
    _app["share_pin"] = ""
    # 登录方式（2026-12-09 open / 2026-12-10 off）：模板回落 pin——只有显式写
    # open/off 才改变行为，clone 下来不配 share_pin 就是原始单人本地模式。
    _app["auth_mode"] = "pin"
    # 隧道部署属本机差异（ADR-0038）：模板一律留空，配置了才启用代理头信任
    _app["trusted_proxy_header"] = ""
    # 启动后是否自动打开页面（2026-12-03）：模板保留 true，脚本/自动化里设 false 就不弹
    _app["open_ui"] = True
    # lan-share 07 联网检索：key 与 api_key 同级敏感，永不进模板；
    # 实验开关模板必须是关（同 pick/category_recall 口径）
    _ws = cfg.setdefault("web_search", {})
    _ws["provider"] = "tavily"   # 2026-12-15：tavily / serper，密钥各存各的
    _ws["api_key"] = ""
    _ws["serper_api_key"] = ""
    _ws["enabled"] = False
    # 官方优先检索是实验开关，模板恒关（同 pick/category_recall 口径）
    _ws["official_first"] = False
    # 答案级联网触发（2026-11-25）：挑证 answerable=no 才联网，模板恒关
    _ws["on_answer_no"] = False
    # 部分可答且缺项涉官方硬事实（ADR-0098）：实验开关，模板恒关
    _ws["on_answer_partial"] = False
    # 实体缺口触发（2026-11-25）：问题点名校/专业而证据里没有才联网，模板恒关
    _ws["on_entity_gap"] = False
    # 省份缺口触发（ADR-0061）：问题点名省份而库里无该省政策文件才联网搜官方，
    # 与 on_entity_gap 同口径，模板恒关
    _ws["on_province_gap"] = False
    # 挑证不可信即联网（ADR-0073）：实验开关，模板恒关
    _ws["on_pick_rule"] = False
    # 联网只服务「需要官方知识/政策」的题（ADR-0073 用户口径）：模板保持开
    _ws["policy_only"] = True
    # 语义主题判定（ADR-0090）：2026-12-17 转正为默认开，不再是实验开关；
    # 显式 false 才是回退字符串词表的实验口径
    _ws["topic_grade"] = True
    _ws["grade_max_tokens"] = 500
    # 直答版报告重检索（ADR-0045）：报告生成前按主题多调一轮桥接，
    # 与 pick/category_recall 同属实验开关，模板恒关；补问条数/轮数上限
    # 是纪律参数（非开关），照原值进模板
    _rp = (cfg.setdefault("intent", {}).setdefault("report", {}))
    _rp["retrieval"] = False
    # 复合问题拆分（ADR-0085）：新判据，模板按键开关口径恒关；app.entries / app.entry_ui
    # 是可见文案（非密钥、非开关），照配置原值进模板。
    _sp = (cfg.setdefault("intent", {}).setdefault("split", {}))
    _sp["enabled"] = False
    if os.path.exists(DST):
        keep_notes(cfg, json.load(open(DST, encoding="utf-8")))
    for section, vals in TEMPLATE_OVERRIDE.items():
        if isinstance(cfg.get(section), dict):
            for k, v in vals.items():
                if k in cfg[section]:
                    cfg[section][k] = v

    out = {"_comment": TIP}
    for k, v in cfg.items():
        if k != "_comment":
            out[k] = v

    # newline="\n"：Windows 默认会把换行写成 CRLF，模板是 JSON（仓库约定 UTF-8
    # 无 BOM、LF），CRLF 会让 git 每次提示行尾转换（2026-12-09 重生成时踩到）。
    with open(DST, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")  # 末尾留换行（code review 抓过缺行）
    print("已生成 %s（密钥已清空，llm/rag 已关闭）" % os.path.basename(DST))
    print("词根数量：%s" % {a["id"]: len(a["keywords"]) for a in out["routing"]["agents"]})


if __name__ == "__main__":
    main()
