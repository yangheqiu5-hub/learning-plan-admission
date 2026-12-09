# -*- coding: utf-8 -*-
"""
按「一次提问」分文件的日志。

用法：
    import qclog
    LOG = qclog.init("app")
    rid = qclog.bind(qid=None, question="孩子现在高一……")   # 开这一问的日志，返回短 ID
    LOG.info("[%s] R-01 路由 → 学习指导师", rid)

落盘：
    logs/20261110/141203-ab12cd-孩子现在高一，想转国际部插班.log
    logs/20261110/_server.log      没有挂到某个问题上的日志（启动、自检、后台线程）

为什么不是按天一个文件：一次问答的链路有二十来条记录，几轮之后按天那个文件里
全是交错的内容，grep 出来还要自己排序。一个文件对应一问，直接打开就是完整链路。

两个进程（成长罗盘 + 检索桥接）各自的日志互不影响，桥接仍写 logs/rag-YYYYMMDD.log。
"""
import logging
import os
import re
import sys
import threading
import time

_LINE_FMT = "%(asctime)s | %(levelname)-5s | %(message)s"
_DATE_FMT = "%H:%M:%S"
_BAD_CHARS = re.compile(r"[\\/:*?\"<>|\s]+")

_ready = {}
_STATE = threading.local()      # 当前线程正服务哪一问
_LOCK = threading.Lock()
_META = {}                      # rid -> (时:分:秒, 文件名片段, 原问题)
_META_MAX = 5000


def _safe_stream():
    """控制台流遇到编码不支持时用 ? 替换，别让日志把自己搞崩。"""
    try:
        return open(sys.stdout.fileno(), "w", encoding=sys.stdout.encoding or "utf-8",
                    errors="replace", closefd=False)
    except Exception:
        return sys.stdout


def _slug(text, limit=24):
    """问题原文 → 能当文件名的片段：去掉 Windows 非法字符，压掉空白。"""
    s = _BAD_CHARS.sub("-", (text or "").strip()).strip("-.")
    return s[:limit] or "无题"


def rid():
    """一次问答的短 ID，用于串起整条链路。"""
    return os.urandom(3).hex()


def bind(qid=None, question=None):
    """把当前线程的日志挂到某一问上，返回这次用的 ID。

    question 只在入口处（/api/prepare、/api/chat/stream）给，用来生成文件名；
    线程池里的子线程只拿得到 rid，文件名从 _META 里查，保证写进同一个文件。
    """
    rid_ = (qid or "").strip() or rid()
    _STATE.qid = rid_
    if question is not None:
        with _LOCK:
            if rid_ not in _META:
                if len(_META) > _META_MAX:
                    for k in list(_META)[: _META_MAX // 2]:
                        _META.pop(k, None)
                _META[rid_] = (time.strftime("%H%M%S"), _slug(question),
                               " ".join(str(question).split())[:200])
    return rid_


def unbind():
    """请求收尾时调用，避免线程复用把后续日志记到上一问头上。"""
    _STATE.qid = None


class _PerQuestionHandler(logging.Handler):
    """每条日志按当前线程绑定的问题写到独立文件；没绑定就进 _server.log。"""

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.setFormatter(logging.Formatter(_LINE_FMT, _DATE_FMT))

    def _path(self, qid):
        day_dir = os.path.join(self.root, time.strftime("%Y%m%d"))
        os.makedirs(day_dir, exist_ok=True)
        if not qid:
            return os.path.join(day_dir, "_server.log")
        stamp, slug, _ = _META.get(qid, ("000000", "无题", ""))
        return os.path.join(day_dir, "%s-%s-%s.log" % (stamp, qid, slug))

    def emit(self, record):
        try:
            qid = getattr(_STATE, "qid", None)
            path = self._path(qid)
            line = self.format(record)
            with _LOCK:
                fresh = not os.path.exists(path) or os.path.getsize(path) == 0
                with open(path, "a", encoding="utf-8") as f:
                    if fresh:
                        f.write("# 成长罗盘日志 · %s\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
                        if qid:
                            f.write("# 问题：%s\n" % (_META.get(qid, ("", "", ""))[2] or "（未记录）"))
                        f.write("#" + "-" * 60 + "\n")
                    f.write(line + "\n")
        except Exception:
            self.handleError(record)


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

    logger = logging.getLogger("qc." + name)
    logger.setLevel(level)
    logger.propagate = False
    if logger.handlers:
        _ready[name] = logger
        return logger

    fh = _PerQuestionHandler(log_dir)
    fh.setLevel(level)
    logger.addHandler(fh)

    ch = logging.StreamHandler(_safe_stream())
    ch.setFormatter(logging.Formatter(_LINE_FMT, _DATE_FMT))
    ch.setLevel(level)
    logger.addHandler(ch)

    _ready[name] = logger
    logger.info("日志目录：%s（每问一个文件，按天分文件夹）", log_dir)
    return logger


def get(name="app"):
    return _ready.get(name) or init(name)


def brief(text, limit=60):
    """日志里展示文本用：压掉换行、截断。"""
    if text is None:
        return ""
    s = " ".join(str(text).split())
    return s[:limit] + ("…" if len(s) > limit else "")
