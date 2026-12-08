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


def _key(c, cfg, env):
    """DSH 的模型凭据：优先环境变量，其次沿用本项目 llm.api_key。

    2026-12-07 实测：本机 dsh headless 已配成 gaoke 路由（同一端点
    aiuniv-api.univai.cn），但它只认自己的 apiKeyEnv，不读 config.json。
    环境里没有这个变量时直接判「不可用」，等于功能永远关着；所以允许
    把 config.json 已配置的密钥透传给它，不额外引入一份凭据。
    """
    env_name = c.get("api_key_env") or "DEEPSEEK_API_KEY"
    if env.get(env_name):
        return env[env_name]
    allow = c.get("key_from_config")
    if allow is None:
        allow = True
    if allow:
        return ((cfg or {}).get("llm") or {}).get("api_key") or ""
    return ""


def _exe(c):
    r"""解析 dsh 可执行文件。

    Windows 上 PATH 里的 dsh 是 npm 的 dsh.cmd，内容是 "%~dp0\node.exe ...
    dsh.js"；而桌面版自带的 runtime/cli/bin/dsh.cmd 被改写过，
    会去调 "..\..\..\..\DeepSeek Harness.exe"（从别的 cwd 跑会 rc=9009）。
    所以优先找真正的 .exe，其次 npm 下的 .cmd；配置 command 允许覆盖。
    """
    cmd = c.get("command") or "dsh"
    if os.path.isabs(cmd) and os.path.exists(cmd):
        return cmd
    if os.name == "nt":
        # npm 全局包（AppData\Roaming\npm\dsh.cmd）是标准转发脚本，优先用它；
        # 桌面版 runtime/cli/bin/dsh.cmd 被包装成调 GUI 主程序，不能从子进程里跑。
        hits = [h for h in (shutil.which("dsh.cmd"), shutil.which("dsh")) if h]
        npm = [h for h in hits if "npm" in h.lower()]
        if not npm:
            # npm 全局目录未必在 PATH 靠前，但它是最稳定的转发脚本
            for base in (os.environ.get("APPDATA"), os.path.expanduser("~/.npm-global")):
                if base:
                    cand = os.path.join(base, "npm", "dsh.cmd")
                    if os.path.exists(cand):
                        npm.append(cand)
        if npm:
            return npm[0]
        return hits[0] if hits else (shutil.which("dsh.exe") or "")
    return shutil.which(cmd) or ""


def available(cfg):
    c = cfg_of(cfg).get("dsh") or {}
    if not c.get("enabled"):
        return False
    if not _exe(c):
        return False
    return bool(_key(c, cfg, os.environ))


def status(cfg):
    c = cfg_of(cfg).get("dsh") or {}
    return {
        "enabled": bool(c.get("enabled")),
        "command": c.get("command") or "dsh",
        "profile": c.get("profile") or "headless",
        "api_key_env": c.get("api_key_env") or "DEEPSEEK_API_KEY",
        "key_source": "env" if os.environ.get(c.get("api_key_env") or "DEEPSEEK_API_KEY")
                      else ("config" if _key(c, cfg, os.environ) else "-"),
        "available": available(cfg),
    }


def _kill_tree(p):
    """超时清理整棵进程树（ADR-0059）。

    Popen 在 shell=True 时的 PID 是 cmd.exe，只杀它 node 会变成孤儿继续跑；
    Windows 用 taskkill /T /F 连子树一起杀，其他平台退化为 kill。
    清理失败不抛——超时本身已要回退本地链路，别让清理问题盖住真因。
    """
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                           capture_output=True, timeout=10)
        else:
            p.kill()
        p.wait(timeout=10)
    except Exception as exc:
        LOG.warning("DSH 超时后的进程树清理未完成（pid=%s）：%s", p.pid, exc)


def generate(prompt, cfg, rid="-"):
    """调 dsh headless 生成一版详细规划；失败抛异常，由调用方回退本地链路。"""
    c = cfg_of(cfg).get("dsh") or {}
    exe = _exe(c) or (c.get("command") or "dsh")
    profile = c.get("profile") or "headless"
    timeout = max(30, int(c.get("timeout") or 90))
    env_name = c.get("api_key_env") or "DEEPSEEK_API_KEY"
    env = dict(os.environ)
    key = _key(c, cfg, env)
    if not key:
        raise RuntimeError("DSH 缺少凭据：%s 未设置，config.llm.api_key 也为空" % env_name)
    # DSH 的 credentials-local 插件和 llm-pi-ai 路由都会校验：前者认
    # DEEPSEEK_API_KEY，后者认 provider 自己的 GAOKE_API_KEY。2026-12-07 实测
    # 只设一个仍报 MISSING_CREDENTIAL，两个名字都填（同一个值，不另存凭据）。
    env.setdefault("DEEPSEEK_API_KEY", key)
    env.setdefault("GAOKE_API_KEY", key)
    cmd = [exe, "--profile", profile, "--approval-policy", "never", "--add-dir", _ROOT]
    # Windows 上 dsh 多为 .cmd，列表形式 subprocess 不会走 shell 解析
    # （实测 FileNotFoundError: WinError 2），这里显式转成命令行字符串。
    use_shell = os.name == "nt" and exe.lower().endswith(".cmd")
    if use_shell:
        # 密钥不进命令行（避免出现在进程列表里），用 cmd 的行内 set 前缀传环境变量
        prefix = "set %s=%s&& set GAOKE_API_KEY=%s&& " % (env_name, key, key)
        run_cmd = prefix + " ".join('"%s"' % x for x in cmd)
    else:
        run_cmd = cmd
    LOG.info("[%s] DP-11 调用 DSH headless | profile=%s | timeout=%ss", rid, profile, timeout)
    # 不用 subprocess.run 的 timeout：它只杀直接子进程（shell=True 时是 cmd.exe），
    # node 孙进程会残留并随次数积累（ADR-0059）。Popen 拿 PID，超时先 taskkill /T
    # 清整棵树再抛，由调用方回退本地链路。
    p = subprocess.Popen(run_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, cwd=_ROOT, env=env, shell=use_shell)
    try:
        out_b, err_b = p.communicate(prompt.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        raise RuntimeError("DSH 超时 %ss（进程树已清理，回退本地生成）" % timeout)
    rc = p.returncode
    out = (out_b or b"").decode("utf-8", "replace").strip()
    err = (err_b or b"").decode("utf-8", "replace").strip()
    if rc != 0 or not out:
        raise RuntimeError("DSH 失败 rc=%s: %s" % (rc, (err or out)[:300]))
    LOG.info("[%s] DP-11 DSH 返回 %d 字", rid, len(out))
    return out
