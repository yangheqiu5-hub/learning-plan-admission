# -*- coding: utf-8 -*-
"""qc_sse_check.py —— SSE 帧协议的离线自检（P2-25，前端 SSE 状态机）。

测什么（wire contract，改键/改格式即破坏前端）：
    Content-Type = text/event-stream；每帧必须是 `data: <json>\\n\\n`；
    帧键只允许 t/error/done/set/consult_closed；正常流以 `{"t"}` 拼接、末帧 `{"done": true}`；
    异常流推 `{"error"}` + 面向家长的 `{"t"}` 文案 + `{"done": true}`，不空流。
    前端按 `\\n\\n` 切分、`data:` 前缀、三键消费；各前端桩已加载真实 app.js 验证渲染，
    本脚本补「服务端产出的帧确实长这样」的契约断言。

用法：
    python .venv/Scripts/python.exe tests/offline/qc_sse_check.py
前置：进程内起服务（端口 8802）；模型用替身；不改仓库 config.json。
口径：任何一条 ❌ 都 exit 1。
"""
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import core.config as appconfig  # noqa: E402
import server  # noqa: E402

TMP = os.path.join(ROOT, ".qc_tmp")
CFG = os.path.join(TMP, "sse-cfg.json")
ORIG = appconfig.CONFIG_PATH
PORT = 8802
BASE = "http://127.0.0.1:%d" % PORT
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
OK, FAIL = [], []
ALLOWED_KEYS = {"t", "error", "done", "set", "consult_closed"}


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(("✅ %s" if cond else "❌ %s " + str(detail)) % name)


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


def prep_cfg():
    os.makedirs(TMP, exist_ok=True)
    cfg = json.load(open(ORIG, encoding="utf-8"))
    app = cfg.setdefault("app", {})
    app["host"] = "127.0.0.1"
    app["share_pin"] = ""
    app["auth_mode"] = "off"
    llm = cfg.setdefault("llm", {})
    llm["enabled"] = True
    llm["api_key"] = "test-key"
    llm["base_url"] = "http://127.0.0.1:7899/v1"
    llm["model"] = "test-model"
    (llm.get("fallback") or {})["enabled"] = False
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def ask(fake):
    server.llm_stream_iter = fake
    body = {"question": "测试帧协议", "qid": "e2e-sse-%d" % int(time.time() * 1000),
            "agent_id": "general", "evidence": [], "gate": {}, "kind": "GENERAL", "flow": "direct"}
    req = urllib.request.Request(BASE + "/api/chat/stream",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with OP.open(req, timeout=60) as resp:
        ct = resp.headers.get("Content-Type", "")
        raw = resp.read().decode("utf-8", "replace")
    return ct, raw


def frames_of(raw):
    """按 \\n\\n 切帧，返回 [(原文, dict)]；格式不合法时 dict 为 None。"""
    out = []
    for part in raw.split("\n\n"):
        part = part.strip()
        if not part:
            continue
        if not part.startswith("data: "):
            out.append((part, None))
            continue
        try:
            out.append((part, json.loads(part[5:].strip())))
        except ValueError:
            out.append((part, None))
    return out


def main():
    prep_cfg()
    appconfig.CONFIG_PATH = CFG
    appconfig._LAST_GOOD["cfg"] = None
    server.detect_intent = lambda *a, **k: ({}, "stub")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        print("[1] 正常流：帧格式与键")
        ct, raw = ask(Fake([["正文", "OK"]]))
        check("Content-Type = text/event-stream", "text/event-stream" in ct, ct)
        fr = frames_of(raw)
        check("每帧都是 data: <json>\\n\\n（无裸行）",
              fr and all(d is not None for _, d in fr),
              [p[:40] for p, d in fr if d is None][:3])
        badkeys = [d for _, d in fr if d is not None and (set(d) - ALLOWED_KEYS or not d)]
        check("帧键只允许 t/error/done/set/consult_closed", not badkeys, badkeys[:3])
        ts = [d["t"] for _, d in fr if d and "t" in d]
        check("t 帧按序拼接 = 正文OK", "".join(ts) == "正文OK", "".join(ts))
        dones = [d for _, d in fr if d and d.get("done")]
        check("末帧 done=true", bool(dones) and fr[-1][1].get("done") is True, fr[-1])
        check("正常流无 error 帧", not any(d and d.get("error") for _, d in fr))

        print("\n[2] 异常流：error + 家长文案 + done，不空流")
        ct, raw = ask(Fake([RuntimeError("模拟断线")]))
        fr = frames_of(raw)
        check("异常流仍按 data: 帧输出", fr and all(d is not None for _, d in fr),
              [p[:40] for p, d in fr if d is None][:3])
        errs = [d["error"] for _, d in fr if d and d.get("error")]
        check("有 error 帧", bool(errs), errs[:2])
        ts = "".join(d["t"] for _, d in fr if d and "t" in d)
        check("有面向家长的 G-09 文案（t 帧）", "这次没能生成回答" in ts, ts[:80])
        check("异常流以 done 收口", fr[-1][1].get("done") is True, fr[-1])
    finally:
        srv.shutdown()
        srv.server_close()
        appconfig.CONFIG_PATH = ORIG
        appconfig._LAST_GOOD["cfg"] = None
        try:
            os.remove(CFG)
        except OSError:
            pass
        try:
            os.rmdir(TMP)
        except OSError:
            pass

    print("\n通过 %d 项，失败 %d 项" % (len(OK), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
