#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""空输出保底（ADR-0044）：模型返回 0 字时自动重试一次，仍空推兜底文案。

用法：python qc_empty_retry.py（离线、无参数；进程内起服务，端口 8794）
前提：仓库根可导入；.qc_tmp/ 可写；不会改写仓库 config.json。
断言：正常一次不重试；先空后有 → 第二次内容生效；两次空 → 兜底文案；抛异常 → G-09 文案且不重试。
"""
import json
import os
import sys
import time
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import core.config as appconfig
import server

TMP = os.path.join(ROOT, ".qc_tmp")
CFG = os.path.join(TMP, "empty-cfg.json")
ORIG = appconfig.CONFIG_PATH
PORT = 8794
BASE = "http://127.0.0.1:%d" % PORT
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
FAIL = []
OK = []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print("✅ %s" % name)
    else:
        FAIL.append(name)
        print("❌ %s %s" % (name, detail))


def prep_cfg():
    os.makedirs(TMP, exist_ok=True)
    cfg = json.load(open(ORIG, encoding="utf-8"))
    app = cfg.setdefault("app", {})
    app["host"] = "127.0.0.1"
    app["share_pin"] = ""
    llm = cfg.setdefault("llm", {})
    llm["enabled"] = True
    llm["api_key"] = "test-key"
    llm["base_url"] = "http://127.0.0.1:7899/v1"
    llm["model"] = "test-model"
    (llm.get("fallback") or {})["enabled"] = False
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


class Fake:
    """按调用次序返回预置结果：list[str] 正常吐字，Exception 抛出。"""

    def __init__(self, seq):
        self.seq = list(seq)
        self.calls = 0

    def __call__(self, cfg, messages):
        self.calls += 1
        step = self.seq[min(self.calls - 1, len(self.seq) - 1)]
        if isinstance(step, Exception):
            raise step
        return iter(step)


def ask(fake, question):
    server.llm_stream_iter = fake
    body = {"question": question, "qid": "e2e-empty-%d" % int(time.time() * 1000),
            "agent_id": "general", "evidence": [], "gate": {}, "kind": "GENERAL", "flow": "direct"}
    req = urllib.request.Request(BASE + "/api/chat/stream",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    raw = OP.open(req, timeout=60).read().decode("utf-8", "replace")
    pieces = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        obj = json.loads(line[5:])
        if "t" in obj:
            pieces.append(obj["t"])
    return "".join(pieces)


def main():
    prep_cfg()
    appconfig.CONFIG_PATH = CFG
    appconfig._LAST_GOOD["cfg"] = None

    server.detect_intent = lambda *a, **k: ({}, "stub")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    th = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # 1 正常一次：不重试
        f = Fake([["正文", "OK"]])
        out = ask(f, "测试正常")
        check("正常一次不重试", f.calls == 1 and out == "正文OK", "calls=%d out=%r" % (f.calls, out[:40]))

        # 2 先空后有：第二次内容生效
        f = Fake([[], ["重试后的回答"]])
        out = ask(f, "测试重试")
        check("空一次后自动重试", f.calls == 2 and "重试后的回答" in out,
              "calls=%d out=%r" % (f.calls, out[:60]))

        # 3 两次都空：推兜底文案，页面不空白
        f = Fake([[], []])
        out = ask(f, "测试全空")
        check("两次空推兜底", f.calls == 2 and "这次模型没有返回内容" in out,
              "calls=%d out=%r" % (f.calls, out[:80]))
        check("两次空仍有可见文字", len(out.strip()) > 20, "len=%d" % len(out))

        # 4 抛异常：G-09 文案，不重试
        f = Fake([RuntimeError("模拟断线")])
        out = ask(f, "测试异常")
        check("异常走 G-09", f.calls == 1 and "这次没能生成回答" in out,
              "calls=%d out=%r" % (f.calls, out[:80]))
        check("异常不叠加兜底", "这次模型没有返回内容" not in out)
    finally:
        srv.shutdown()
        srv.server_close()
        appconfig.CONFIG_PATH = ORIG
        appconfig._LAST_GOOD["cfg"] = None
        try:
            os.remove(CFG)
            os.rmdir(TMP)
        except OSError:
            pass
    print("\n通过 %d 项，失败 %d 项" % (len(OK), len(FAIL)))
    if FAIL:
        print("失败：%s" % "、".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
