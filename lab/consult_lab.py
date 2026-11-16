# -*- coding: utf-8 -*-
"""复刻实验台 · 独立最小服务（ADR-0020 决策 9 形态 B 原型；剧本 = T1 移植底稿）。

与启程生产链路完全隔离：不经判定 / 表单 / 检索 / 档案，LLM 直连。
复用：core.llm.llm_stream_iter（流式 + 主备切换 + 熔断）、core.config.load_config（热加载）。
验收口径见 docs/tasks/20261116-差别诊断试点任务清单草案.md 与 ADR-0020。

启动：双击 start_lab.bat，或 .venv/Scripts/python.exe lab/consult_lab.py
端口：8778（LAB_PORT 可覆盖）
"""
import json
import os
import re
import socket
import sys
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LAB = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(LAB)
sys.path.insert(0, ROOT)

from core.config import load_config  # noqa: E402
from core.llm import llm_stream_iter  # noqa: E402

PORT = int(os.environ.get("LAB_PORT") or 8778)
SESSIONS = os.path.join(LAB, "sessions")
PLAYBOOK = os.path.join(LAB, "playbook.md")
MAX_ROUNDS = 15   # 每条家长消息计一轮，服务端封顶（ADR-0020 决策 9 双保险）
WRAP_FROM = 13    # 从第 13 轮起注入收口提示

# 复刻对照表 · 硬指标词表（自动判；13 维度覆盖由前端人工勾选，不进服务端）
# 冒烟抓过一次漏检：家长说「班主任反映」，词表只写「老师反映」没命中——
# 第三方负面评价改用正则覆盖人+动词的组合（老师/班主任/校长/园长 × 反映/说/建议/提到/反馈）。
NEG_RE = re.compile(r"(班主任|老师|校长|园长)\s*(反映|说|建议|提到|提过|反馈|评价)"
                    r"|测评|机构\s*(说|诊断|测过)|别人(说|家说)")
PROBE_WORDS = ("在家", "平时", "家里", "自己玩", "喜欢的", "放松", "一个人", "独处",
               "玩的时候", "不上学", "课余")
DOSE_RE = re.compile(r"每天|每周|每次|每两周|[一二两三四五六七八九十\d]+\s*[分~—-]*\s*[一二两三四五六七八九十\d]*\s*分钟")
REVIEW_RE = re.compile(r"[一二两三四五六七八九十\d]+\s*(周|个月)|复盘|再评估|复查|再看|观察")
WRAP_RE = re.compile(r"先抓|先做|我的建议|建议是|综合来看|总结|最重要")


def _load_playbook():
    if not os.path.exists(PLAYBOOK):
        return ""
    return open(PLAYBOOK, encoding="utf-8").read()


def _valid_msgs(raw):
    out = []
    for m in raw or []:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") \
                and str(m.get("content") or "").strip():
            out.append({"role": m["role"], "content": str(m["content"])})
    return out


def _append_trace(sid, rnd, user_text, asst_text):
    """每轮问答落双份留痕：jsonl（机器）+ md（人读）。"""
    os.makedirs(SESSIONS, exist_ok=True)
    ts = time.strftime("%H:%M:%S")
    with open(os.path.join(SESSIONS, sid + ".jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": ts, "round": rnd, "role": "user", "content": user_text},
                           ensure_ascii=False) + "\n")
        f.write(json.dumps({"ts": ts, "round": rnd, "role": "assistant", "content": asst_text},
                           ensure_ascii=False) + "\n")
    with open(os.path.join(SESSIONS, sid + ".md"), "a", encoding="utf-8") as f:
        f.write("【家长 · 第 %d 轮 · %s】\n%s\n\n【顾问 · 第 %d 轮】\n%s\n\n"
                % (rnd, ts, user_text, rnd, asst_text))


def _snip(text, n=60):
    return str(text).replace("\n", " ")[:n] + ("…" if len(str(text)) > n else "")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ConsultLab/1.0"

    # ---------- 基础 helper（模式照 server.py） ----------
    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8", "ignore") or "{}")
        except Exception:
            return {}

    def _file(self, path, ctype):
        if not os.path.exists(path):
            self._json({"error": "file not found: %s" % os.path.basename(path)}, 404)
            return
        data = open(path, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _sse_send(self, obj):
        self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
        self.wfile.flush()

    def log_message(self, fmt, *args):
        sys.stdout.write("[lab] %s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
        sys.stdout.flush()

    # ---------- 路由 ----------
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._file(os.path.join(LAB, "lab.html"), "text/html; charset=utf-8")
        elif self.path == "/playbook.md":
            self._file(PLAYBOOK, "text/plain; charset=utf-8")
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            # 每个 POST 必须无条件先读体：漏读的字节会留在 keep-alive 连接里，
            # 被拼进下一条请求的请求行——浏览器复用长连接时表现为
            # HTTP 501 Unsupported method（curl 每次新连接，冒烟抓不到）。
            payload = self._body()
            if self.path == "/api/session/new":
                self._new_session(payload)
            elif self.path == "/api/script/save":
                self._save_script(payload)
            elif self.path == "/api/chat/stream":
                self._chat(payload)
            elif self.path == "/api/score":
                self._score(payload)
            elif self.path == "/api/score/save":
                self._score_save(payload)
            else:
                self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # 服务端兜底：单请求异常不拖垮实验台
            try:
                self._json({"error": "server error: %s" % str(exc)[:160]}, 500)
            except Exception:
                pass

    # ---------- 业务 ----------
    def _new_session(self, payload):
        sid = "%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:4])
        self._json({"ok": True, "session_id": sid})

    def _save_script(self, payload):
        text = str(payload.get("text") or "")
        if not text.strip():
            self._json({"error": "剧本为空，拒绝保存（清空请直接编辑文件）"}, 400)
            return
        with open(PLAYBOOK, "w", encoding="utf-8") as f:
            f.write(text)
        self._json({"ok": True, "saved_at": time.strftime("%H:%M:%S")})

    def _chat(self, body):
        sid = str(body.get("session_id") or "anon")
        msgs = _valid_msgs(body.get("messages"))
        rounds = sum(1 for m in msgs if m["role"] == "user")
        if not msgs or msgs[-1]["role"] != "user":
            self._json({"error": "messages 必须以家长消息结尾"}, 400)
            return
        if rounds > MAX_ROUNDS:
            self._json({"error": "已达 %d 轮上限，请点「出对照表」收口" % MAX_ROUNDS}, 429)
            return
        system = _load_playbook()
        if not system.strip():
            self._json({"error": "剧本为空（lab/playbook.md）"}, 500)
            return
        if rounds >= WRAP_FROM:
            system += ("\n\n【轮次提示】现在是第 %d 轮（上限 %d 轮）。信息已经问得差不多，"
                       "本轮不要再开新话题，直接收口：定性结论、先抓的一两件事、"
                       "每件的剂量与复查节奏。" % (rounds, MAX_ROUNDS))
        payload = [{"role": "system", "content": system}] + msgs
        # 九板块收口报告较长（实测 2500—3500 字），生产 config 的 4000 会截断——
        # 实验台内放宽到 8000，不动 config.json（生产口径不受实验影响）。
        cfg = load_config()
        if isinstance(cfg.get("llm"), dict) and cfg["llm"].get("max_tokens", 0) < 8000:
            cfg = dict(cfg)
            cfg["llm"] = dict(cfg["llm"])
            cfg["llm"]["max_tokens"] = 8000
        self._sse_start()
        reply = []
        try:
            for piece in llm_stream_iter(cfg, payload):
                reply.append(piece)
                self._sse_send({"t": piece})
            self._sse_send({"done": True})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                self._sse_send({"error": "模型调用失败：%s" % str(exc)[:160]})
            except Exception:
                pass
        finally:
            if reply:
                try:
                    _append_trace(sid, rounds, msgs[-1]["content"], "".join(reply))
                except Exception as exc:
                    sys.stdout.write("[lab] 留痕失败：%s\n" % exc)


    def _score(self, body):
        """复刻对照表 · 硬指标自动判：探针触发 / 剂量复查 / 收口与问句统计。"""
        msgs = _valid_msgs(body.get("messages"))
        rounds = sum(1 for m in msgs if m["role"] == "user")
        probe_events = []
        for i, m in enumerate(msgs):
            if m["role"] == "user" and NEG_RE.search(m["content"]):
                nxt = msgs[i + 1]["content"] if i + 1 < len(msgs) and msgs[i + 1]["role"] == "assistant" else ""
                probe_events.append({"user": _snip(m["content"]),
                                     "triggered": any(w in nxt for w in PROBE_WORDS),
                                     "reply": _snip(nxt)})
        assts = [m["content"] for m in msgs if m["role"] == "assistant"]
        last = assts[-1] if assts else ""
        self._json({"ok": True, "metrics": {
            "rounds": rounds,
            "probe_total": len(probe_events),
            "probe_hit": sum(1 for p in probe_events if p["triggered"]),
            "probe_events": probe_events,
            "wrap_detected": bool(WRAP_RE.search(last)) if last else False,
            "last_has_dosage": bool(DOSE_RE.search(last)) if last else False,
            "last_has_review": bool(REVIEW_RE.search(last)) if last else False,
            "last_questions": len(re.findall(r"[？?]", last)),
        }})

    def _score_save(self, body):
        sid = str(body.get("session_id") or "anon")
        score = body.get("score") or {}
        if not score:
            self._json({"error": "对照表内容为空"}, 400)
            return
        os.makedirs(SESSIONS, exist_ok=True)
        path = os.path.join(SESSIONS, sid + ".score.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "score": score},
                      f, ensure_ascii=False, indent=2)
        self._json({"ok": True, "path": path})


def _port_busy(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def main():
    if _port_busy(PORT):
        print("[lab] port %d is busy - another lab instance running?" % PORT)
        sys.exit(1)
    os.makedirs(SESSIONS, exist_ok=True)
    url = "http://127.0.0.1:%d" % PORT
    print("=" * 52)
    print("  Qicheng Consult Lab  ->  %s" % url)
    print("  playbook : %s" % ("ok" if os.path.exists(PLAYBOOK) else "MISSING (lab/playbook.md)"))
    print("  sessions : %s" % SESSIONS)
    print("=" * 52)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    if not os.environ.get("LAB_NO_BROWSER"):
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[lab] bye.")


if __name__ == "__main__":
    main()
