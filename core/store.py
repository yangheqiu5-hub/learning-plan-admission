# -*- coding: utf-8 -*-
"""档案与会话的落盘：只做读写，不含业务判断。"""
import json
import os

from core.config import DATA, PROFILE_PATH, SESSION_PATH

def read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def active_child(profile):
    kids = profile.get("children") or []
    if not kids:
        return {}
    aid = profile.get("activeId")
    for k in kids:
        if k.get("id") == aid:
            return k
    return kids[0]
