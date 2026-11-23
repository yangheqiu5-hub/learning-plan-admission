# -*- coding: utf-8 -*-
"""轻账号存储（lan-share SPEC 决策 3/4）：手机号当 ID + 统一口令 + 每账号档案。

为什么不是短信验证码：内网已知同事的归因场景，要的是「谁问了什么」，
不是「证明手机号的主人」——口令即门禁。对外开放公测要接短信时，
账号表已有 phone 字段、登录集中在 server 一个路由，加发码接口即可，不动架构。

总开关 = config.app.share_pin：未配置/为空 → 账号系统整体关闭，
所有接口行为与单人本地模式完全一致（回退 = 清空口令，热加载即生效）。

数据全在 data/（.gitignore 的 data/* 默认忽略，不进 git）：
    accounts.json     手机号 → {name, created, last_seen}
    tokens.json        令牌 → {phone, created}（落盘持久化，进程重启不掉线）
    accounts/<手机号>/profile.json   每账号一个档案槽（children 多孩结构照旧）
"""
import os
import re
import threading
import time
import uuid

from core.config import DATA
from core.store import read_json, write_json

_LOCK = threading.Lock()
_PHONE_RE = re.compile(r"^\d{6,15}$")  # 内网归因用，宽进：纯数字即可，不校验运营商号段
_NAME_MAX = 20

ACCOUNTS_PATH = os.path.join(DATA, "accounts.json")
TOKENS_PATH = os.path.join(DATA, "tokens.json")
ACC_DIR = os.path.join(DATA, "accounts")


def auth_pin(cfg):
    return str(((cfg or {}).get("app") or {}).get("share_pin") or "").strip()


def auth_enabled(cfg):
    """口令配置了才启用账号系统；空 = 本地单人模式（现状不变）。"""
    return bool(auth_pin(cfg))


def _accounts():
    return read_json(ACCOUNTS_PATH, {}) or {}


def account(phone):
    return _accounts().get(phone) or None


def list_accounts():
    return _accounts()


def login(phone, name, pin, cfg):
    """登录/建号一体：口令对 → 已有号登录、没有号建号，签发新令牌。

    返回 (ok, payload)；失败时 payload 带 error 与 code（400 格式错 / 403 口令错），
    成功时带 ok/token/phone/name。
    """
    phone = str(phone or "").strip()
    name = str(name or "").strip()
    if not _PHONE_RE.match(phone):
        return False, {"error": "手机号格式不对（纯数字 6-15 位）", "code": 400}
    if not name or len(name) > _NAME_MAX:
        return False, {"error": "请填写姓名（20 字内）", "code": 400}
    if str(pin or "").strip() != auth_pin(cfg):
        return False, {"error": "口令不对", "code": 403}
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    token = uuid.uuid4().hex
    with _LOCK:
        accs = _accounts()
        rec = accs.get(phone) or {"phone": phone, "created": now}
        rec["name"] = name
        rec["last_seen"] = now
        accs[phone] = rec
        write_json(ACCOUNTS_PATH, accs)
        toks = read_json(TOKENS_PATH, {}) or {}
        toks[token] = {"phone": phone, "created": now}
        write_json(TOKENS_PATH, toks)
    return True, {"ok": True, "token": token, "phone": phone, "name": name}


def check_token(token):
    """令牌 → 手机号；无效返回 None。"""
    token = str(token or "").strip()
    if not token:
        return None
    rec = (read_json(TOKENS_PATH, {}) or {}).get(token)
    return (rec or {}).get("phone") or None


def profile_path(phone):
    return os.path.join(ACC_DIR, str(phone), "profile.json")


def read_profile(phone):
    return read_json(profile_path(phone), {"activeId": None, "children": []})


def write_profile(phone, data):
    os.makedirs(os.path.dirname(profile_path(phone)), exist_ok=True)
    write_json(profile_path(phone), data)


def touch(phone):
    """更新最近活跃。只在登录与档案读写时调——不逐请求刷盘。"""
    with _LOCK:
        accs = _accounts()
        rec = accs.get(phone)
        if not rec:
            return
        rec["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
        write_json(ACCOUNTS_PATH, accs)
