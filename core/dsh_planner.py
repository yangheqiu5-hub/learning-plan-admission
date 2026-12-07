# -*- coding: utf-8 -*-
"""DSH 详细规划适配器（可选，config.deep_plan.dsh 门控）。

DSH 是 agent，不是 chat completion；把它接在「详细规划答案生成」这一层，
必须限制作用域和超时，失败后回退本地 OpenAI 兼容链路。当前运行环境没有
DEEPSEEK_API_KEY（nested dsh headless 报 MISSING_CREDENTIAL），所以默认
不会真的调用；配置里保留这条路，凭据到位后把 enabled 打开即可。
"""
import os
import shutil
import subprocess

import qclog

LOG = qclog.get("app")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def cfg_of(cfg):
    return ((cfg or {}).get("intent") or {}).get("deep_plan") or {}


def available(cfg):
    c = cfg_of(cfg).get("dsh") or {}
    if not c.get("enabled"):
        return False
    exe = c.get("command") or "dsh"
    if not shutil.which(exe):
        return False
    env_name = c.get("api_key_env") or "DEEPSEEK_API_KEY"
    return bool(os.environ.get(env_name))


def status(cfg):
    c = cfg_of(cfg).get("dsh") or {}
    return {
        "enabled": bool(c.get("enabled")),
        "command": c.get("command") or "dsh",
        "profile": c.get("profile") or "headless",
        "api_key_env": c.get("api_key_env") or "DEEPSEEK_API_KEY",
        "available": available(cfg),
    }


def generate(prompt, cfg, rid="-"):
    """调 dsh headless 生成一版详细规划；失败抛异常，由调用方回退本地链路。"""
    c = cfg_of(cfg).get("dsh") or {}
    exe = c.get("command") or "dsh"
    profile = c.get("profile") or "headless"
    timeout = max(30, int(c.get("timeout") or 90))
    env_name = c.get("api_key_env") or "DEEPSEEK_API_KEY"
    env = dict(os.environ)
    if not env.get(env_name):
        raise RuntimeError("DSH 缺少凭据：%s 未设置" % env_name)
    cmd = [exe, "--profile", profile, "--approval-policy", "never", "--add-dir", _ROOT]
    LOG.info("[%s] DP-11 调用 DSH headless | profile=%s | timeout=%ss", rid, profile, timeout)
    try:
        r = subprocess.run(cmd, input=prompt, text=True, capture_output=True,
                           timeout=timeout, cwd=_ROOT, env=env)
    except subprocess.TimeoutExpired:
        raise RuntimeError("DSH 超时 %ss" % timeout)
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if r.returncode != 0 or not out:
        raise RuntimeError("DSH 失败 rc=%s: %s" % (r.returncode, (err or out)[:300]))
    LOG.info("[%s] DP-11 DSH 返回 %d 字", rid, len(out))
    return out
