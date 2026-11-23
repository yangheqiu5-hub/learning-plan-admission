# -*- coding: utf-8 -*-
"""档案与会话的落盘：只做读写，不含业务判断。"""
import json
import os
import time
import uuid

from core.config import DATA, PROFILE_PATH, SESSION_PATH

def read_json(path, default):
    if not os.path.exists(path):
        return default
    for _ in range(3):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except PermissionError:
            # Windows 上 write_json 的 os.replace 换文件瞬间，并发 open 可能
            # 吃到瞬时共享冲突（lan-share code-review P1-3）。直接吞掉回默认
            # 会把一次写抖动放大成「令牌校验失败→401→前端清令牌强制重登」，
            # 小退避重试；重试后仍失败按老口径回默认值。
            time.sleep(0.02)
        except Exception:
            return default
    return default


def write_json(path, obj):
    # tmp 名带唯一后缀（P1-4）：固定 .tmp 时两个并发写者共写一个临时文件，
    # 内容交错后 os.replace 会把坏 JSON 落盘（下一次 read_json 吞异常回默认
    # 空档 = 档案静默丢失）。
    tmp = "%s.%s.tmp" % (path, uuid.uuid4().hex[:8])
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    try:
        os.replace(tmp, path)
    except PermissionError:
        # 读者正握着旧文件的瞬间 replace 可能吃共享冲突（P1-3）：退避重试
        # 一次，仍失败异常上抛——调用方记日志，不静默丢数据。
        time.sleep(0.05)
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
