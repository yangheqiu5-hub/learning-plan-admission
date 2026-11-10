# -*- coding: utf-8 -*-
"""功能插件发现：扫描 plugins/ 目录，把每个功能官装进调度。

插件最小形态只要求一个 manifest.json：

    plugins/<id>/
        manifest.json    必备：id / name / persona / keywords / slots
        prompt.md        可选：追加到 system 的角色说明，空文件或纯注释则不追加
        patterns.json    可选：本题专用回答骨架，覆盖全局策略
        handler.py       可选：需要自定义检索或后处理时才写代码

热拔插靠三条：
  1. 目录扫描，不维护注册表——删目录即下线
  2. manifest 的 enabled=false 可临时摘掉，不用删文件
  3. 单个插件读失败只记日志，不影响其他插件启动

目录为空时回落到 config.json 的 routing.agents，
保证老配置、老部署在没建插件目录的情况下照常跑。
"""
import json
import os

from core.config import ROOT

# general 永远排最后：调度兜底靠 id 取，不用位置；但接口层用 agents[-1] 兜底，顺序要稳
_GENERAL_LAST = 1


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def _usable_prompt(text):
    """剥掉 HTML/Markdown 注释后，只剩空行就视为没写内容。

    新插件的 prompt.md 默认是一整段说明注释，如果按行首判断，
    注释中间那几行会被当成正文塞进 system，白白多出两百多字。
    所以要先整段剥离 `<!-- ... -->` 再看剩下什么。
    """
    import re

    body = re.sub(r"<!--.*?-->", "", text or "", flags=re.S)
    for line in body.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            return body.strip()
    return ""


def load_experts(root=None, cfg=None):
    """返回插件列表，每项结构与旧 routing.agents 的 agent 兼容。

    额外字段：
        _dir     插件目录，检索/提示词要用自己的文件时按它找
        _prompt  prompt.md 正文（已过滤纯注释）
        _patterns patterns.json 内容，没有则为 {}
    """
    base = os.path.join(root or ROOT, "plugins")
    out = []
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            d = os.path.join(base, name)
            if name.startswith("_") or not os.path.isdir(d):
                continue
            man = _read_json(os.path.join(d, "manifest.json"))
            if not isinstance(man, dict):
                continue
            if not man.get("enabled", True):
                continue
            man.setdefault("id", name)
            man.setdefault("name", name)
            man.setdefault("persona", "")
            man.setdefault("keywords", [])
            man.setdefault("slots", [])
            man["_dir"] = d
            man["_prompt"] = _usable_prompt(_read_text(os.path.join(d, "prompt.md")))
            man["_patterns"] = _read_json(os.path.join(d, "patterns.json"), {}) or {}
            out.append(man)

    if not out and cfg:
        # 目录为空才回落，避免「配置里改了插件、目录里还有旧文件」时两套并存
        out = [dict(a) for a in (cfg.get("routing") or {}).get("agents") or []]

    out.sort(key=lambda a: (_GENERAL_LAST if a.get("id") == "general" else 0,
                            a.get("priority", 50)))
    return out


def expert_by_id(expert_id, root=None, cfg=None):
    for a in load_experts(root=root, cfg=cfg):
        if a.get("id") == expert_id:
            return a
    return None
