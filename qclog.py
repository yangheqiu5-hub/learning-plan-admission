# -*- coding: utf-8 -*-
"""
轻量文件日志。

用法：
    import qclog
    LOG = qclog.init("app")          # logs/app-20261109.log
    rid = qclog.rid()
    LOG.info("[%s] R-01 路由 → 学习指导师", rid)

约定：
  - 按天分文件，落盘 logs/ 目录（不存在自动创建）
  - 同时输出到控制台，方便双击 bat 时直接看
  - 每条日志带上一次问答的短 ID，便于 grep 出完整链路
"""
import logging
import os
import sys
import time

_FACTORY_DEFAULT = "%(asctime)s | %(levelname)-5s | %(message)s"
_DATE_DEFAULT = "%H:%M:%S"

_ready = {}


def _safe_stream():
    """控制台流遇到编码不支持时用 ? 替换，别让日志把自己搞崩。"""
    try:
        return open(sys.stdout.fileno(), "w", encoding=sys.stdout.encoding or "utf-8",
                    errors="replace", closefd=False)
    except Exception:
        return sys.stdout


def init(name="app", log_dir=None, level=logging.INFO):
    """初始化并返回 logger；同名重复调用返回同一个实例。"""
    if name in _ready:
        return _ready[name]

    if log_dir is None:
        log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(log_dir, exist_ok=True)

    path = os.path.join(log_dir, "%s-%s.log" % (name, time.strftime("%Y%m%d")))

    logger = logging.getLogger("qc." + name)
    logger.setLevel(level)
    logger.propagate = False
    if logger.handlers:
        _ready[name] = logger
        return logger

    fmt = logging.Formatter(_FACTORY_DEFAULT, _DATE_DEFAULT)

    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(level)
    logger.addHandler(fh)

    ch = logging.StreamHandler(_safe_stream())
    ch.setFormatter(fmt)
    ch.setLevel(level)
    logger.addHandler(ch)

    _ready[name] = logger
    logger.info("日志文件：%s", path)
    return logger


def get(name="app"):
    return _ready.get(name) or init(name)


def rid():
    """一次问答的短 ID，用于串起整条链路。"""
    return os.urandom(3).hex()


def brief(text, limit=60):
    """日志里展示文本用：压掉换行、截断。"""
    if text is None:
        return ""
    s = " ".join(str(text).split())
    return s[:limit] + ("…" if len(s) > limit else "")
