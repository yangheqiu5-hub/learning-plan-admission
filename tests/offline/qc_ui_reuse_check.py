# -*- coding: utf-8 -*-
"""重启不新开窗口 · 验收（ADR-0047）

用户原话（2026-12-03）：「以后你每次重启服务，弹出网页版的问答界面，直接再上一次的
基础上更新，刷新页面，不要每次都新弹出一个网页」。

机制：
  · server.py 每次起进程换一个 BOOT_ID，随 GET /api/ui/ping 下发；
  · 前端 watchBoot 每 4 秒读一次，BOOT_ID 变了 → location.reload()（同一页同一窗口），
    流式/生成报告中跳过；
  · 服务端只对本机来源的 ping 写 data/.ui_heartbeat；重启时 _page_already_open()
    先看心跳新鲜度（UI_BEAT_WINDOW=10 秒）：新鲜 → 不弹窗（[UI-01]），过期 → 照常弹。

本脚本分三段（全部进程内/子进程，绝不改仓库 config.json）：
  A. 进程内接口口径（12 断言）
  B. 跨进程真重启：A 起服务 → 页面轮询 → 停 A → 新进程判「页面还开着」（4 断言）
  C. 前端 watchBoot DOM 桩（7 断言，调 node）

用法：
  PYTHONUTF8=1 .venv/Scripts/python.exe qc_ui_reuse_check.py
前置：仓库内有 .venv；Node 可选（缺了就跳过 C 段并明确打印）。

口径：
  · 用 /api/ui/ping 而不是 /api/health —— health 要探桥接，桥接没起时固定约 2.0 秒，
    4 秒一拍太重（本脚本会实测这一点）；
  · 心跳只记本机来源（窗口只弹在这台机器上，同事内网页面开着不算）；
  · 心跳必须落文件（判断发生在重启后的新进程里，进程内变量已随退出丢失）。
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

TMP = os.path.join(ROOT, ".qc_tmp")
os.makedirs(TMP, exist_ok=True)
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
if not os.path.exists(PY):
    PY = sys.executable

CFG = os.path.join(TMP, "cfg_ui_reuse.json")
with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
    _raw = json.load(f)
_raw.setdefault("app", {}).update({"host": "127.0.0.1", "open_ui": False})
with open(CFG, "w", encoding="utf-8") as f:
    json.dump(_raw, f, ensure_ascii=False, indent=2)
os.environ["QC_UI_REUSE_CFG"] = CFG

FAIL = []


def ok(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond or not extra else "  → " + str(extra)))
    if not cond:
        FAIL.append(name)


def get(base, path):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(base + path, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


# ============ A. 进程内接口口径 ============
print("\n[A] 接口与判定口径（进程内 8794）")
import core.config as C  # noqa: E402

C.CONFIG_PATH = CFG
import server  # noqa: E402

# A 段只验心跳口径：把窗口枚举打成空，否则本机桌面上真实开着的「启程」窗口
# 会让「冷启动该弹窗」这类断言失真（窗口判断单独在 A2 段用纯函数验）。
_real_find = server._find_ui_windows
server._find_ui_windows = lambda cfg=None: (False, [])   # 枚举不可用 → 走心跳口径

beat = server._UI_BEAT
srv = ThreadingHTTPServer(("127.0.0.1", 8794), server.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.4)
B = "http://127.0.0.1:8794"

t0 = time.time()
p = get(B, "/api/ui/ping")
dt = time.time() - t0
ok("ping 回 boot_id", bool(p.get("boot_id")), p.get("boot_id"))
ok("boot_id 与进程常量一致", p.get("boot_id") == server.BOOT_ID)
ok("ping 不探桥接（<0.5 秒）", dt < 0.5, round(dt, 3))
ok("ping 写了心跳文件", os.path.exists(beat) and server._read_ui_beat() > 0)

# 裸 /api/health 不记心跳（看门狗/验收脚本口径，不能冒充页面）
server._UI_BEAT_WRITE["t"] = 0.0
old = time.time() - 3600
with open(beat, "w", encoding="utf-8") as f:
    f.write("%.3f" % old)
get(B, "/api/health")
ok("裸 health 不写心跳（看门狗不当页面）", abs(server._read_ui_beat() - old) < 1)

# health 也带 boot_id（前端 connect 首连时取基准）
h = get(B, "/api/health")
ok("health 也回 boot_id", h.get("boot_id") == server.BOOT_ID)

# 页面开着 → 判 True 且不白等
server._UI_BEAT_WRITE["t"] = 0.0
get(B, "/api/ui/ping")
t0 = time.time()
opened = server._page_already_open()
ok("页面还开着 → 判为已有页面（不新开窗口）", opened is True, opened)
ok("判定不拖启动（无需等第二轮心跳）", time.time() - t0 < 1, round(time.time() - t0, 2))
ok("_ui_alive 认新鲜心跳", server._ui_alive() is True)

# 后台标签节流：心跳 90 秒前（浏览器把定时器节流到约一分钟一拍）仍算开着
with open(beat, "w", encoding="utf-8") as f:
    f.write("%.3f" % (time.time() - 90))
ok("心跳 90 秒前（后台标签节流）→ 仍判页面开着", server._ui_alive() is True)

# 冷启动 → 立刻 False，不拖延
with open(beat, "w", encoding="utf-8") as f:
    f.write("%.3f" % (time.time() - 3600))
t0 = time.time()
opened = server._page_already_open()
ok("心跳过期 → 判为没有页面（该弹窗）", opened is False, opened)
ok("冷启动不拖延", time.time() - t0 < 1, round(time.time() - t0, 2))
ok("_ui_alive 认过期心跳为关窗", server._ui_alive() is False)

# 端口占用分支用 _ui_alive 拦：页面开着 → 不再开窗
server._UI_BEAT_WRITE["t"] = 0.0
get(B, "/api/ui/ping")
ok("端口占用+页面开着 → _ui_alive=True（拦掉弹窗）", server._ui_alive() is True)

srv.shutdown()
time.sleep(0.3)


# ============ A2. 窗口标题判断（纯函数，不依赖真实桌面） ============
print("\n[A2] 窗口标题判断（外部事实，老页面也认）")
cfg_real = C.load_config()
_tp = server._ui_title_parts(cfg_real)
_td = " · ".join(_tp)
ok("特征串 = name+subtitle", _tp == [cfg_real["app"]["name"], cfg_real["app"]["subtitle"]], _tp)
ok("主页面标题命中", server._title_matches(_td, cfg_real) is True)
ok("普通浏览器标签（带浏览器后缀）也命中",
   server._title_matches(_td + " - 个人 - Microsoft Edge", cfg_real) is True)
ok("管理台不算主页面（不会把管理台提上来）",
   server._title_matches("启程 · 管理台", cfg_real) is False)
ok("无关窗口不命中", server._title_matches("微信", cfg_real) is False)
ok("空标题不命中", server._title_matches("", cfg_real) is False)

# 有窗口 → 认为页面开着（不必等心跳）
server._find_ui_windows = lambda cfg=None: (True, [12345])
ok("桌面有窗口 → _page_already_open=True", server._page_already_open(cfg_real) is True)

# 关键：窗口枚举可用但没窗口 → 即使心跳新鲜也必须判 False。否则页面已经死掉、
# 心跳还在 120 秒窗口内残留，重启就既不弹窗、也没页面可刷，用户完全看不到界面
# （2026-12-03 实测踩到的坑：页面 16:05:27 停止轮询，之后三次重启全部静默）。
with open(beat, "w", encoding="utf-8") as f:
    f.write("%.3f" % time.time())
server._find_ui_windows = lambda cfg=None: (True, [])
ok("枚举可用+无窗口+心跳新鲜 → 仍判 False（心跳残留不能冒充页面）",
   server._page_already_open(cfg_real) is False)

# 枚举不可用（非 Windows / 权限受限）才退回心跳
server._find_ui_windows = lambda cfg=None: (False, [])
ok("枚举不可用+心跳新鲜 → 退回心跳判 True",
   server._page_already_open(cfg_real) is True)
with open(beat, "w", encoding="utf-8") as f:
    f.write("%.3f" % (time.time() - 3600))
ok("枚举不可用+心跳过期 → False（该弹窗）",
   server._page_already_open(cfg_real) is False)
server._find_ui_windows = _real_find


# ============ B. 跨进程真重启 ============
print("\n[B] 跨进程真重启（A 起服务 → 页面轮询 → 停 A → 新进程判）")
HELPER = os.path.join(TMP, "qc_ui_reuse_child.py")
with open(HELPER, "w", encoding="utf-8") as f:
    f.write('''# -*- coding: utf-8 -*-
"""qc_ui_reuse_check.py 的子进程：--serve 起服务 / --probe 判「页面还开着」/ --cold 删心跳判。"""
import os, sys, threading, time, urllib.request
sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import core.config as C
C.CONFIG_PATH = os.environ["QC_UI_REUSE_CFG"]
import server
# 子进程里屏蔽真实桌面窗口，只验心跳口径（窗口判断在 A2 用纯函数验）
server._find_ui_windows = lambda cfg=None: (False, [])   # 枚举不可用 → 走心跳口径
mode, port = sys.argv[1], int(sys.argv[2])
if mode == "--serve":
    sys.argv = ["server.py", str(port)]
    server.main()
elif mode == "--probe":
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", port), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.3)
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def poll():
        end = time.time() + 8
        while time.time() < end:
            try:
                op.open("http://127.0.0.1:%d/api/ui/ping" % port, timeout=2).read()
            except Exception:
                pass
            time.sleep(0.5)
    threading.Thread(target=poll, daemon=True).start()
    time.sleep(0.3)
    print("PROBE=%s" % ("True" if server._page_already_open() else "False"))
    srv.shutdown()
elif mode == "--cold":
    if os.path.exists(server._UI_BEAT):
        os.remove(server._UI_BEAT)
    print("PROBE=%s" % ("True" if server._page_already_open() else "False"))
''')

PORT = 8795


def child(mode):
    r = subprocess.run([PY, HELPER, mode, str(PORT)], cwd=ROOT, env=os.environ.copy(),
                       capture_output=True, text=True, encoding="utf-8", timeout=90)
    for line in (r.stdout or "").splitlines():
        if line.startswith("PROBE="):
            return line.split("=", 1)[1].strip()
    print(r.stdout, r.stderr)
    raise SystemExit("子进程没给结果（%s）" % mode)


def wait_up():
    for _ in range(80):
        try:
            return get("http://127.0.0.1:%d" % PORT, "/api/ui/ping")
        except Exception:
            time.sleep(0.3)
    raise SystemExit("子进程服务没起来")


if os.path.exists(beat):
    os.remove(beat)
ok("冷启动：没有页面 → 该弹窗", child("--cold") == "False")

log_a = open(os.path.join(TMP, "qc_ui_reuse_a.log"), "w", encoding="utf-8")
a = subprocess.Popen([PY, HELPER, "--serve", str(PORT)], cwd=ROOT, env=os.environ.copy(),
                     stdout=log_a, stderr=subprocess.STDOUT)
h = wait_up()
ok("A 起服务并回 boot_id", bool(h.get("boot_id")), h.get("boot_id"))
ok("页面轮询写了心跳", os.path.exists(beat))
a.terminate()
try:
    a.wait(timeout=10)
except subprocess.TimeoutExpired:
    a.kill()

ok("重启后新进程判「页面还开着」→ 不再新开窗口", child("--probe") == "True")

with open(beat, "w", encoding="utf-8") as f:
    f.write("%.3f" % (time.time() - 3600))
ok("页面关掉（心跳过期）→ 该弹窗", child("--cold") == "False")


# ============ C. 前端 watchBoot DOM 桩 ============
print("\n[C] 前端 watchBoot 判定（DOM 桩）")
node = shutil.which("node")
if not node:
    print("  --   跳过：本机没有 node")
else:
    JS = os.path.join(TMP, "qc_ui_reuse_watch.js")
    with open(JS, "w", encoding="utf-8") as f:
        f.write(r'''#!/usr/bin/env node
/* qc_ui_reuse_check.py 的 C 段：真实 app.js 进 DOM 桩，验 watchBoot 判定。 */
const fs = require('fs'); const path = require('path'); const vm = require('vm');
const ROOT = process.argv[2];
const src = fs.readFileSync(path.join(ROOT, 'app.js'), 'utf8');
const nodes = new Map(); const registry = { f: [], i: [], chips: [] };
function makeEl(sel) {
  return { _sel: sel, innerHTML: '', textContent: '', value: '', style: {}, dataset: {},
    classList: { _s: new Set(), add(c){this._s.add(c);}, remove(c){this._s.delete(c);},
      toggle(c,on){on?this._s.add(c):this._s.delete(c);}, contains(c){return this._s.has(c);} },
    appendChild(){}, addEventListener(){}, remove(){}, focus(){}, click(){},
    scrollIntoView(){}, scrollHeight: 0, querySelector(){return null;}, querySelectorAll(){return [];} };
}
const q = (sel) => { const m = sel.match(/\[data-iv="([^"]+)"\]/);
  if (m) return registry.chips.filter(c => c.dataset.iv === m[1])[0] || null;
  if (!nodes.has(sel)) nodes.set(sel, makeEl(sel)); return nodes.get(sel); };
const qa = (sel) => (sel.indexOf('data-f') >= 0 ? registry.f : (sel.indexOf('data-i') >= 0 ? registry.i : []));
const ls = { _d:{}, getItem(k){return k in this._d?this._d[k]:null;}, setItem(k,v){this._d[k]=String(v);}, removeItem(k){delete this._d[k];} };
let reloads = 0, fails = false;
let health = { ok:true, boot_id:'A', llm:{}, rag:{}, app:{}, auth:false };
const sandbox = { console, setTimeout, clearTimeout, setInterval, clearInterval,
  URLSearchParams, AbortController, Promise, Math, Date, JSON,
  fetch: () => fails ? Promise.reject(new Error('offline'))
    : Promise.resolve({ ok:true, status:200, json: () => Promise.resolve(health) }),
  confirm: () => true,
  location: { protocol:'http:', search:'', href:'http://127.0.0.1:8777/', reload(){ reloads++; } },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  localStorage: ls, sessionStorage: ls,
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  document: { title:'', body:{scrollHeight:0}, querySelector:q, querySelectorAll:qa,
    createElement:(t)=>makeEl(t), getElementById:(id)=>q('#'+id), addEventListener(){} },
  window: { scrollTo(){}, print(){}, addEventListener(){} } };
sandbox.window.document = sandbox.document; sandbox.globalThis = sandbox;
vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src + '\n;globalThis.__t={S,watchBoot,noteBootId};\n', sandbox, { filename:'app.js' });
const T = sandbox.__t; const out = [];
const ok = (n,c,e) => out.push({ pass:!!c, name:n, extra:e||'' });
(async () => {
  T.noteBootId({ boot_id:'A' }); await T.watchBoot();
  ok('boot_id 没变 → 不刷新', reloads === 0, 'reloads='+reloads);
  health = { ...health, boot_id:'B' }; await T.watchBoot();
  ok('boot_id 变了 → 原地刷新（同页同窗）', reloads === 1, 'reloads='+reloads);
  reloads = 0; T.noteBootId({ boot_id:'B' }); health = { ...health, boot_id:'C' };
  T.S.streaming = true; await T.watchBoot();
  ok('流式中不刷新（不打断输出）', reloads === 0, 'reloads='+reloads);
  T.S.streaming = false; await T.watchBoot();
  ok('答完后下一拍刷新', reloads === 1, 'reloads='+reloads);
  reloads = 0; T.noteBootId({ boot_id:'C' }); health = { ...health, boot_id:'D' };
  T.S.reporting = true; await T.watchBoot();
  ok('生成报告中不刷新', reloads === 0, 'reloads='+reloads);
  T.S.reporting = false; await T.watchBoot();
  ok('报告结束后下一拍刷新', reloads === 1, 'reloads='+reloads);
  reloads = 0; fails = true; let threw = false;
  try { await T.watchBoot(); } catch (e) { threw = true; }
  ok('服务未起 → 静默不抛、不刷新', !threw && reloads === 0, 'throws='+threw);
  const bad = out.filter(x => !x.pass);
  out.forEach(x => console.log((x.pass?'  ok   ':'  FAIL ')+x.name+(x.pass||!x.extra?'':'  → '+x.extra)));
  console.log('\n' + (out.length-bad.length) + '/' + out.length + ' 通过');
  process.exit(bad.length ? 1 : 0);
})();
''')
    r = subprocess.run([node, JS, ROOT], capture_output=True, text=True,
                       encoding="utf-8", timeout=120)
    print("\n".join("  " + ln for ln in (r.stdout or "").strip().splitlines()))
    if r.returncode != 0:
        FAIL.append("C 段前端桩")
    if r.stderr.strip():
        print(r.stderr.strip()[:800])

print("\n" + ("全部通过" if not FAIL else "失败 %d 项：%s" % (len(FAIL), FAIL)))
sys.exit(1 if FAIL else 0)
