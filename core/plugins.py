# -*- coding: utf-8 -*-
"""功能插件发现：扫描 plugins/ 目录，把每个功能官装进调度。

插件最小形态只要求一个 manifest.json：

    plugins/<id>/
        manifest.json    必备：id / name / persona / keywords / slots
        prompt.md        可选：追加到 system 的角色说明，空文件或纯注释则不追加

热拔插靠三条：
  1. 目录扫描，不维护注册表——删目录即下线
  2. manifest 的 enabled=false 可临时摘掉，不用删文件
  3. 单个插件读失败只记日志（P-01），不影响其他插件启动

没有任何插件子目录时回落到 config.json 的 routing.agents，
保证老配置、老部署在没建插件目录的情况下照常跑；目录里有插件但全部
enabled=false 属于有意下线，不回落——否则「全部禁用」会变成「旧配置复活」。
"""
import json
import os
import re

import qclog

from core.config import ROOT

LOG = qclog.get("app")

# general 永远排最后：调度兜底靠 id 取，不用位置；但接口层用 agents[-1] 兜底，顺序要稳
_GENERAL_LAST = 1

# 扫描结果按「目录 + 每个 manifest/prompt 的 mtime 与大小」缓存：一问会在
# dispatch / chat / report 各调一次 load_experts，不缓存就要把十几个 prompt.md
# 重复读三遍。任一文件改动后指纹变化，下一问自动重扫。
_CACHE = {"key": None, "agents": ([], False)}


def _read_json(path, default=None):
    """读 JSON；文件不存在按缺省处理，存在但读/解析失败留 P-01 日志。"""
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as exc:
        LOG.warning("[plugins] P-01 读取失败（%s）：%s", path, exc)
        return default


def _read_text(path):
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as exc:
        LOG.warning("[plugins] P-01 读取失败（%s）：%s", path, exc)
        return ""


def _usable_prompt(text):
    """剥掉 HTML/Markdown 注释后，只剩空行就视为没写内容。

    新插件的 prompt.md 默认是一整段说明注释，如果按行首判断，
    注释中间那几行会被当成正文塞进 system，白白多出两百多字。
    所以要先整段剥离 `<!-- ... -->` 再看剩下什么。
    """
    body = re.sub(r"<!--.*?-->", "", text or "", flags=re.S)
    for line in body.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            return body.strip()
    return ""


def _signature(base):
    """插件目录的变更指纹：目录名 + manifest/prompt 的 mtime 与大小。"""
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return None
    sig = []
    for name in names:
        d = os.path.join(base, name)
        if name.startswith("_") or not os.path.isdir(d):
            continue
        marks = []
        for fn in ("manifest.json", "prompt.md"):
            try:
                st = os.stat(os.path.join(d, fn))
                marks.append((st.st_mtime, st.st_size))
            except OSError:
                marks.append(None)
        sig.append((name, tuple(marks)))
    return (base, tuple(sig))


def _scan(base):
    """扫一遍插件目录；返回 (agents, 是否存在插件子目录)。"""
    out = []
    saw_dir = False
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out, saw_dir
    for name in names:
        d = os.path.join(base, name)
        if name.startswith("_") or not os.path.isdir(d):
            continue
        saw_dir = True
        man_path = os.path.join(d, "manifest.json")
        man = _read_json(man_path)
        if not isinstance(man, dict):
            # 解析失败已在 _read_json 记过 P-01；这里只补「合法 JSON 但不是对象」
            if man is not None:
                LOG.warning("[plugins] P-01 manifest 不是 JSON 对象：%s", man_path)
            continue
        if not man.get("enabled", True):
            continue
        man.setdefault("id", name)
        man.setdefault("name", man["id"])
        man.setdefault("persona", "")
        # 类型必须校验：keywords 写成字符串时 for kw in ... 会逐字符匹配，规则全歪
        if not isinstance(man.get("keywords"), list):
            LOG.warning("[plugins] P-01 keywords 不是数组，按空处理：%s", man_path)
            man["keywords"] = []
        if not isinstance(man.get("slots"), list):
            LOG.warning("[plugins] P-01 slots 不是数组，按空处理：%s", man_path)
            man["slots"] = []
        man["_dir"] = d
        man["_prompt"] = _usable_prompt(_read_text(os.path.join(d, "prompt.md")))
        out.append(man)
    return out, saw_dir


def _priority(agent):
    """priority 允许缺省/写坏：字符串也能排序，坏值落 50 而不是让 sort 抛 TypeError。"""
    try:
        return int(agent.get("priority", 50))
    except (TypeError, ValueError):
        return 50


def load_experts(root=None, cfg=None):
    """返回插件列表，每项结构与旧 routing.agents 的 agent 兼容。

    额外字段：
        _dir     插件目录，检索/提示词要用自己的文件时按它找
        _prompt  prompt.md 正文（已过滤纯注释）

    扫描结果按文件指纹缓存，同一份目录下重复调用不再读盘。
    """
    base = os.path.join(root or ROOT, "plugins")
    sig = _signature(base)
    if sig is not None and _CACHE.get("key") == sig:
        agents, saw_dir = _CACHE["agents"]
        out = [dict(a) for a in agents]
    else:
        out, saw_dir = _scan(base)
        if sig is not None:
            _CACHE["key"] = sig
            _CACHE["agents"] = (out, saw_dir)

    if not saw_dir and cfg:
        # 没有任何插件子目录才回落；目录里有插件但全部禁用是有意下线，不复活旧配置
        out = [dict(a) for a in (cfg.get("routing") or {}).get("agents") or []]

    out.sort(key=lambda a: (_GENERAL_LAST if a.get("id") == "general" else 0,
                            _priority(a)))
    if not out:
        # 插件全被禁用/写坏时调度为空：日志留痕，调用方按空专家降级，不要静默
        LOG.warning("[plugins] P-02 没有可用插件（%s）：请检查 manifest 的 enabled 与格式", base)
    return out


def expert_by_id(expert_id, root=None, cfg=None):
    for a in load_experts(root=root, cfg=cfg):
        if a.get("id") == expert_id:
            return a
    return None
