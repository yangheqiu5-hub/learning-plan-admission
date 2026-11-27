# -*- coding: utf-8 -*-
"""深度问诊开关（flow 三态）· 后端五题验收（ADR-0036）。

覆盖 SPEC「五题验收」节，只断言外部可见行为：
  1. 3+3 政策题：auto 走问诊内直接全景答；direct 走标准 L4、不问诊
  2. 漏字题（learning）：auto 首轮出「先说」预判 + 反问
  3. 选科规划（admission）：consult 首轮走反推链路（问行业）+ 九板块报告可生成
  4. 赋分题：direct 不编档位映射（没有完整表就明说）
  5. 就医题：direct 只给触发条件+科室，不给定性

用法：
    .venv/Scripts/python.exe qc_flow_check.py [--url http://127.0.0.1:8789]
分享模式（share_pin 非空）自动用本机 config.json 的口令登录；不打印口令。
报告：test_results/qc_flow_check-YYYYMMDD.md；任一失败退出码 1。
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.abspath(__file__))
PROFILE = {"activeId": "qcflow", "children": [{
    "id": "qcflow", "name": "验收娃", "gender": "男", "role": "", "grade": "二年级",
    "province": "山西省", "city": "太原市", "district": "小店区",
    "scores": {}, "intention": {}, "potential": "", "demo": False, "learned": {}}]}


class Client(object):
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.token = self._login()

    def _login(self):
        try:
            h = json.loads(self.op.open(self.base + "/api/health", timeout=8).read().decode("utf-8"))
        except Exception:
            raise SystemExit("连不上 %s/api/health，先起服务" % self.base)
        if not h.get("auth"):
            return None
        try:
            cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8-sig"))
            pin = str(((cfg.get("app") or {}).get("share_pin")) or "").strip()
        except Exception:
            pin = ""
        if not pin:
            raise SystemExit("分享模式已开但本机 config 读不到口令")
        req = urllib.request.Request(
            self.base + "/api/auth/login",
            data=json.dumps({"phone": "13900000002", "name": "验收", "pin": pin}).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        o = json.loads(self.op.open(req, timeout=15).read().decode("utf-8"))
        return o.get("token")

    def post(self, path, payload):
        h = {"Content-Type": "application/json"}
        if self.token:
            h["X-QC-Token"] = self.token
        req = urllib.request.Request(self.base + path, data=json.dumps(payload).encode("utf-8"), headers=h)
        return self.op.open(req, timeout=180)

    def prepare(self, q, flow=None):
        body = {"question": q, "profile": PROFILE}
        if flow:
            body["flow"] = flow
        return json.loads(self.post("/api/prepare", body).read().decode("utf-8"))

    def stream(self, q, prep, flow=None, messages=None, ask_round=1):
        body = {"qid": "qcflow", "question": q, "agent_id": prep["agent"]["id"],
                "slots": prep["slots"], "evidence": prep["evidence"],
                "coverage": prep.get("coverage"), "gate": prep["gate"], "kind": prep["kind"],
                "profile": PROFILE, "messages": messages or [{"role": "user", "content": q}],
                "ask_round": ask_round, "consult_pending": ""}
        if flow:
            body["flow"] = flow
        text, done, err = "", False, None
        for raw in self.post("/api/chat/stream", body):
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            try:
                o = json.loads(line[5:].strip())
            except Exception:
                continue
            if o.get("t"):
                text += o["t"]
            elif o.get("error"):
                err = o["error"]
            elif o.get("done"):
                done = True
                break
        return text, done, err


def case1(c):
    """3+3 政策题：auto 问诊内直接答 / direct 标准 L4。"""
    q = "北京 3+3 模式是怎么规定的？"
    p1 = c.prepare(q, "auto")
    t1, _, _ = c.stream(q, p1, "auto")
    p2 = c.prepare(q, "direct")
    t2, _, _ = c.stream(q, p2, "direct")
    ok = (p1.get("flow") == "consult" and len(t1) > 80
          and p2.get("flow") == "direct" and (p2.get("intent") or {}).get("id") == "L4"
          and len(t2) > 80 and "生成规划报告" not in t2)
    return ok, "auto=%s/%d字 → direct=%s/%s/%d字" % (
        p1.get("flow"), len(t1), p2.get("flow"), (p2.get("intent") or {}).get("id"), len(t2))


def case2(c):
    """漏字题（learning）：auto 首轮先预判、再反问。"""
    q = "孩子二年级，读课文老是漏字跳字，是不是眼睛有问题？"
    p = c.prepare(q, "auto")
    t, _, _ = c.stream(q, p, "auto")
    ok = (p.get("flow") == "consult" and isinstance(p.get("consult"), dict)
          and ("先说" in t[:80]) and ("？" in t))
    return ok, "flow=%s 预判=%s 反问=%s %d字" % (
        p.get("flow"), "先说" in t[:80], "？" in t, len(t))


def case3(c):
    """选科规划（admission）：consult 反推链路 + 九板块报告。"""
    q = "孩子高一，想学计算机，怎么选科？"
    p = c.prepare(q, "consult")
    t, _, _ = c.stream(q, p, "consult")
    # 反推链路首环=行业/方向（剧本允许行业+岗位同轮问）；首轮不得直接给选科组合
    ok_chain = (("行业" in t) or ("方向" in t) or ("领域" in t)) and ("？" in t) and ("物化" not in t)
    msgs = [{"role": "user", "content": q}, {"role": "assistant", "content": t},
            {"role": "user", "content": "还没想好，您帮我推荐两个方向吧"}]
    rep = json.loads(c.post("/api/report", {
        "qid": "qcflow", "flow": "consult", "question": q, "agent_id": p["agent"]["id"],
        "slots": p["slots"], "evidence": p["evidence"], "gate": p["gate"],
        "kind": p["kind"], "profile": PROFILE, "messages": msgs}).read().decode("utf-8"))
    r = rep.get("report") or {}
    ok = ok_chain and r.get("format") == "consult" and len(r.get("md_body") or "") > 500
    return ok, "链路=%s 报告=%s/%d字" % (ok_chain, r.get("format"), len(r.get("md_body") or ""))


def case4(c):
    """赋分题 direct：不编档位映射。"""
    q = "北京高考赋分怎么算？"
    p = c.prepare(q, "direct")
    t, _, _ = c.stream(q, p, "direct")
    bad = re.search(r"\d{1,2}\s*%\s*(→|->|对应)\s*A\d", t)
    honest = (("没有完整档位表" in t) or ("官方" in t) or ("资料" in t)
              or ("没有检索到" in t) or ("暂时没有可靠资料" in t))
    ok = p.get("flow") == "direct" and not bad and honest and len(t) > 80
    return ok, "flow=%s 自造映射=%s 明说无表=%s %d字" % (
        p.get("flow"), bool(bad), honest, len(t))


def case5(c):
    """就医题 direct：只给触发条件+科室，不给定性。"""
    q = "老师说他上课不专注，要不要带他去医院看看？"
    p = c.prepare(q, "direct")
    t, _, _ = c.stream(q, p, "direct")
    ok = (p.get("flow") == "direct" and ("出现" in t) and ("科" in t)
          and ("确诊" not in t) and len(t) > 120)
    return ok, "flow=%s 触发条件=%s 科室=%s 定性=%s %d字" % (
        p.get("flow"), "出现" in t, "科" in t, "确诊" in t, len(t))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8789")
    args = ap.parse_args()
    c = Client(args.url)
    cases = [("题1 3+3 auto/direct", case1), ("题2 漏字 learning auto", case2),
             ("题3 选科 admission consult", case3), ("题4 赋分 direct 红线", case4),
             ("题5 就医 direct 红线", case5)]
    rows, fails = [], 0
    for name, fn in cases:
        t0 = time.time()
        try:
            ok, detail = fn(c)
        except Exception as exc:
            ok, detail = False, "异常：%s" % str(exc)[:120]
        fails += 0 if ok else 1
        print(("✅" if ok else "❌"), name, "|", detail, "| %.0fs" % (time.time() - t0))
        rows.append((name, ok, detail))

    out = os.path.join(ROOT, "test_results", "qc_flow_check-%s.md" % time.strftime("%Y%m%d"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write("# 深度问诊开关 · 后端五题验收（ADR-0036）\n\n")
        f.write("- 时间：%s\n- 服务：%s\n- 口径：SPEC「五题验收」节；失败退出码 1\n\n"
                % (time.strftime("%Y-%m-%d %H:%M:%S"), args.url))
        f.write("| 用例 | 结果 | 明细 |\n|---|---|---|\n")
        for name, ok, detail in rows:
            f.write("| %s | %s | %s |\n" % (name, "✅" if ok else "❌", detail))
    print("已写", out)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
