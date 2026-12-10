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

import qclog
from core.config import DATA
from core.store import read_json, write_json

LOG = qclog.get("app")

_LOCK = threading.Lock()
_PHONE_RE = re.compile(r"^\d{6,15}$")  # 内网归因用，宽进：纯数字即可，不校验运营商号段
_NAME_MAX = 20
_PIN_FAILS = 0     # 口令失败计数（P2-7 节流）：错一次多睡 0.3s，封顶 3s
_TOUCHED = {}      # touch 分钟级去重（P1-3 写频治理）：每账号每分钟最多刷一次盘

ACCOUNTS_PATH = os.path.join(DATA, "accounts.json")
TOKENS_PATH = os.path.join(DATA, "tokens.json")
ACC_DIR = os.path.join(DATA, "accounts")


def auth_pin(cfg):
    return str(((cfg or {}).get("app") or {}).get("share_pin") or "").strip()


def auth_mode(cfg):
    """登录方式：`pin`（要口令，旧口径）/ `open`（只要手机号+姓名）/ `off`（不要登录）。

    · pin ：不写就是它，老配置行为一字不变（云端继续保持口令）。
    · open：2026-12-09 需求 7，手机号+姓名即身份，不校验口令。等价于「谁都能
      凭手机号读写该账号档案」，只能用于本机/内网试用；server 启动横幅会警告。
    · off ：完全关闭账号系统（2026-12-10 本机运行不要登录）——health.auth=false、
      不弹登录页、档案回落到共享 data/profile.json 的单人口径，与「从没配过
      share_pin」的原始本地模式完全一致。多人归因场景（内网分享/公网）不能开。
    """
    mode = str(((cfg or {}).get("app") or {}).get("auth_mode") or "").strip().lower()
    if mode in ("open", "off"):
        return mode
    return "pin"


def auth_enabled(cfg):
    """账号系统是否启用。

    旧口径：配了口令才启用（空 = 本地单人模式，行为一字不变）。
    open（2026-12-09 需求 7）：即使没有 share_pin 也启用——「手机号+姓名」就是
    身份，档案要跟账号走，只是不再校验口令。
    off（2026-12-10）：任何情况下都不启用，本机单人模式，不弹登录。
    """
    mode = auth_mode(cfg)
    if mode == "off":
        return False
    if mode == "open":
        return True
    return bool(auth_pin(cfg))


def _accounts():
    return read_json(ACCOUNTS_PATH, {}) or {}


def account(phone):
    return _accounts().get(phone) or None


def list_accounts():
    return _accounts()


def login(phone, name, pin, cfg):
    """登录/建号一体：手机号+姓名 → 已有号登录、没有号建号，签发新令牌。

    口令是否校验由 app.auth_mode 决定（ADR 前的旧行为 = pin）：
      · pin  ：必须与 app.share_pin 一致，连续错递增延迟（P2-7 节流）
      · open ：不校验口令（2026-12-09 需求 7），只要手机号+姓名
      · off  ：账号系统已关闭（2026-12-10），直接拒绝，令牌不再签发
    返回 (ok, payload)；失败时 payload 带 error 与 code（400 格式错 / 403 口令错），
    成功时带 ok/token/phone/name。
    """
    global _PIN_FAILS
    if auth_mode(cfg) == "off":
        return False, {"error": "本地模式无需登录", "code": 400}
    phone = str(phone or "").strip()
    name = str(name or "").strip()
    if not _PHONE_RE.match(phone):
        return False, {"error": "手机号格式不对（纯数字 6-15 位）", "code": 400}
    if not name or len(name) > _NAME_MAX:
        return False, {"error": "请填写姓名（20 字内）", "code": 400}
    if auth_mode(cfg) == "pin" and str(pin or "").strip() != auth_pin(cfg):
        _PIN_FAILS += 1
        time.sleep(min(0.3 * _PIN_FAILS, 3.0))
        return False, {"error": "口令不对", "code": 403}
    _PIN_FAILS = 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    token = uuid.uuid4().hex
    try:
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
    except Exception as exc:
        # 写失败不静默（显式降级铁律）：登录失败让用户重试，不把半截状态当成功
        LOG.warning("[auth] A-01 登录写账号/令牌失败（%s）：%s", phone, exc)
        return False, {"error": "账号存储暂时不可用，请稍后重试", "code": 500}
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
    try:
        write_json(profile_path(phone), data)
    except Exception as exc:
        LOG.warning("[auth] A-01 档案写失败（%s）：%s", phone, exc)
        raise


def touch(phone):
    """更新最近活跃。分钟级去重——同账号同一分钟内不重复刷盘（P1-3 写频治理：
    原先每次开页/每次读档案都写一次，多账号在线时写频无谓放大共享冲突窗口）。"""
    minute = time.strftime("%Y%m%d%H%M")
    if _TOUCHED.get(phone) == minute:
        return
    try:
        with _LOCK:
            accs = _accounts()
            rec = accs.get(phone)
            if not rec:
                return
            rec["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
            write_json(ACCOUNTS_PATH, accs)
    except Exception as exc:
        LOG.warning("[auth] A-01 账号表写失败（touch %s）：%s", phone, exc)
        return
    _TOUCHED[phone] = minute
