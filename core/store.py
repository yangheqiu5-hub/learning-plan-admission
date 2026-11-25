# -*- coding: utf-8 -*-
"""档案与会话的落盘：只做读写，不含业务判断。"""
import json
import os
import time
import uuid

import qclog

LOG = qclog.get("app")


def _quarantine(path, exc):
    """坏文件改名留证，再让调用方回默认。

    不备份就直接回默认值，下一次写会覆盖原文件——档案/令牌的现场永久丢失，
    日志里也查不到任何痕迹。改名后至少还能人工捞回。
    """
    bad = "%s.bad-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
    try:
        os.replace(path, bad)
        LOG.warning("[store] S-02 读取失败，已备份为 %s：%s",
                    os.path.basename(bad), exc)
    except OSError as err:
        LOG.warning("[store] S-02 读取失败且备份失败（%s）：%s | %s",
                    path, exc, err)


def read_json(path, default):
    if not os.path.exists(path):
        return default
    for _ in range(3):
        try:
            # utf-8-sig：带 BOM 的 JSON（PowerShell 误写、手工编辑）也能正常解析，
            # 不会被当成坏文件静默回默认。
            with open(path, encoding="utf-8-sig") as f:
                return json.load(f)
        except PermissionError:
            # Windows 上 write_json 的 os.replace 换文件瞬间，并发 open 可能
            # 吃到瞬时共享冲突（lan-share code-review P1-3）。直接吞掉回默认
            # 会把一次写抖动放大成「令牌校验失败→401→前端清令牌强制重登」，
            # 小退避重试；重试后仍失败按老口径回默认值。
            time.sleep(0.02)
        except (OSError, ValueError) as exc:
            # ValueError 覆盖 JSONDecodeError / UnicodeDecodeError：文件已坏，
            # 留证后回默认，不再静默。
            _quarantine(path, exc)
            return default
    # 三次都撞上共享冲突：不再无限等，但留一行日志，否则 401 强制重登的问题
    # 以后还是没法归因。
    LOG.warning("[store] S-01 读取重试 3 次仍失败，按默认值返回（%s）", path)
    return default


def write_json(path, obj):
    # tmp 名带唯一后缀（P1-4）：固定 .tmp 时两个并发写者共写一个临时文件，
    # 内容交错后 os.replace 会把坏 JSON 落盘（下一次 read_json 吞异常回默认
    # 空档 = 档案静默丢失）。
    tmp = "%s.%s.tmp" % (path, uuid.uuid4().hex[:8])
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        try:
            os.replace(tmp, path)
        except PermissionError:
            # 读者正握着旧文件的瞬间 replace 可能吃共享冲突（P1-3）：退避重试
            # 一次，仍失败异常上抛——调用方记日志，不静默丢数据。
            time.sleep(0.05)
            os.replace(tmp, path)
    finally:
        # 失败路径清掉临时文件，避免反复失败在 data/ 里积垃圾。
        # replace 成功后 tmp 已不存在，这里的判断是安全的。
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError as exc:
                LOG.warning("[store] S-03 临时文件清理失败（%s）：%s", tmp, exc)


def active_child(profile):
    # 客户端传来的 profile 可能不是 dict（旧版本地存储、手工构造），
    # 直接 .get 会 AttributeError 把整个请求打成 500。
    if not isinstance(profile, dict):
        return {}
    kids = profile.get("children") or []
    if not isinstance(kids, list) or not kids:
        return {}
    aid = profile.get("activeId")
    for k in kids:
        if isinstance(k, dict) and k.get("id") == aid:
            return k
    return kids[0] if isinstance(kids[0], dict) else {}
