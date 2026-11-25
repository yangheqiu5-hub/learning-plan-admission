# -*- coding: utf-8 -*-
"""全局路径、静态资源类型与配置加载。

ROOT 指向项目根（本文件在 core/ 下，所以取上两级），
其余路径常量全部基于 ROOT，搬目录不会把数据写到别处。
"""
import json
import os
import shutil
import sys

import qclog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = qclog.get("app")
DATA = os.path.join(ROOT, "data")
CONFIG_PATH = os.path.join(ROOT, "config.json")
CONFIG_EXAMPLE = os.path.join(ROOT, "config.example.json")
PROFILE_PATH = os.path.join(DATA, "profile.json")
SESSION_PATH = os.path.join(DATA, "sessions.json")

os.makedirs(DATA, exist_ok=True)

FAST = os.environ.get("QC_FAST") == "1"

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def ensure_config():
    """首次运行时从模板生成 config.json（模板不含密钥）。"""
    if os.path.exists(CONFIG_PATH):
        return
    if os.path.exists(CONFIG_EXAMPLE):
        shutil.copyfile(CONFIG_EXAMPLE, CONFIG_PATH)
        print("[config] 已从 config.example.json 生成 config.json，请填入 llm.api_key 后再使用真实模型。")


_LAST_GOOD = {"cfg": None}


def load_config():
    """读配置。每次调用都读盘，改配置无需重启。

    读不出来（JSON 写坏、文件被改名）时沿用上一次成功加载的结果并记 E-12，
    避免手滑少个逗号就让所有接口一起 500；从来没成功过则照常抛错——
    宁可第一个请求就暴露，也不拿空配置静默跑。
    """
    path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else CONFIG_EXAMPLE
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        if _LAST_GOOD["cfg"] is None:
            LOG.error("E-12 配置读取失败（%s）：%s；无可用旧配置，直接抛错", path, e)
            raise
        LOG.error("E-12 配置读取失败（%s）：%s；沿用上一次成功加载的配置", path, e)
        return _LAST_GOOD["cfg"]
    _LAST_GOOD["cfg"] = cfg
    return cfg
