#!/usr/bin/env node
/* DEEP 开关 · 前端桩检查（零依赖，node qc_deep_mode_check.js）
 *
 * 覆盖 ADR-0036 前端面：开关渲染与急停隐藏、localStorage 记忆、
 * deepFlow() 三态取值、中途切换 confirm/重开新对话、报告按钮按 flow 显隐。
 * 真实 app.js 全量加载进最小 DOM 桩（同 qc_profile_check.js 的做法）；
 * 视觉部分仍需人工打开页面看。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '..', '..', 'app.js'), 'utf8');

/* ---------------- 最小 DOM 桩（同 qc_profile_check.js） ---------------- */
const nodes = new Map();
const absent = new Set();
const registry = { f: [], i: [], chips: [] };

function makeEl(sel) {
  return {
    _sel: sel, innerHTML: '', textContent: '', value: '', style: {}, dataset: {},
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
      toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    appendChild() {}, addEventListener() {}, remove() {}, focus() {}, click() {},
    scrollIntoView() {}, scrollHeight: 0,
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
}
const q = (sel) => {
  if (absent.has(sel)) return null;
  const m = sel.match(/\[data-iv="([^"]+)"\]/);
  if (m) return registry.chips.filter(c => c.dataset.iv === m[1])[0] || null;
  if (!nodes.has(sel)) nodes.set(sel, makeEl(sel));
  return nodes.get(sel);
};
const qa = (sel) => {
  if (sel.indexOf('data-f') >= 0) return registry.f;
  if (sel.indexOf('data-i') >= 0) return registry.i;
  return [];
};

const lsStub = {
  _d: {},
  getItem(k) { return k in this._d ? this._d[k] : null; },
  setItem(k, v) { this._d[k] = String(v); },
  removeItem(k) { delete this._d[k]; },
};
let confirmRet = true;

const sandbox = {
  console,
  setTimeout, clearTimeout, setInterval, clearInterval,
  URLSearchParams, AbortController, Promise, Math, Date, JSON,
  fetch: () => Promise.reject(new Error('offline（桩检查不打服务）')),
  confirm: () => confirmRet,
  location: { protocol: 'http:', search: '', href: 'http://127.0.0.1:8777/' },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  localStorage: lsStub,
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  document: {
    title: '',
    body: { scrollHeight: 0 },
    querySelector: q, querySelectorAll: qa,
    createElement: (t) => makeEl(t),
    getElementById: (id) => q('#' + id),
    addEventListener() {},
  },
  window: { scrollTo() {}, print() {}, addEventListener() {} },
};
sandbox.window.document = sandbox.document;
sandbox.globalThis = sandbox;

/* 把脚本内的 const 符号挂出来供测试体引用（同 qc_profile_check.js 的做法） */
const EXPOSE = '\n;globalThis.__t = { S, LS, deepFlow, applyHealth, bindDeepMode, aiEl, '
  + 'curConv, newConv, save, load, md2html, switchTab, updateDeepRowVisibility, updateReportRowVisibility, reportTarget, reportRowState, bindReportBtn };\n';

vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src + EXPOSE, sandbox, { filename: 'app.js' });

const T = sandbox.__t;
const out = [];
const ok = (name, cond, extra) => out.push({ pass: !!cond, name, extra: extra || '' });

/* 1. 初始态：开关关、deepFlow=auto */
ok('初始 deepFlow=auto', T.deepFlow() === 'auto', T.deepFlow());

/* 2. 急停关闭：health.deep_mode=false → 入口隐藏、一律 auto */
T.applyHealth({ app: { deep_mode: false }, llm: { ready: false }, rag: { enabled: false }, auth: false });
ok('急停后入口隐藏', q('#deepRow').classList.contains('hidden'));
ok('急停后复选不勾', q('#deepMode').checked === false);
q('#deepMode').checked = true;   // 有人手欠勾上也无效：S.deepMode 未置位
ok('急停后 deepFlow 仍 auto', T.deepFlow() === 'auto');

/* 3. 急停打开：入口显示，开关记忆生效 */
T.S.deepMode = false;
T.applyHealth({ app: { deep_mode: true }, llm: { ready: true }, rag: { enabled: false }, auth: false });
ok('急停打开后入口显示', !q('#deepRow').classList.contains('hidden'));
T.bindDeepMode();
q('#deepMode').checked = true;
q('#deepMode').onchange();
ok('勾选后 deepFlow=consult', T.deepFlow() === 'consult');
ok('勾选后写入 localStorage', lsStub.getItem('qc_deep_mode') === 'true', String(lsStub.getItem('qc_deep_mode')));

/* 4. 会话中途切换：confirm 通过 → 重开新对话并生效 */
T.S.convs = [{ id: 'c1', title: '新对话', msgs: [{ role: 'user', text: 'x' }], updatedAt: Date.now() }];
T.S.activeConvId = 'c1';
confirmRet = true;
q('#deepMode').checked = false;
q('#deepMode').onchange();
ok('中途切→重开新对话', T.S.activeConvId !== 'c1');
ok('切回后 deepFlow=auto、记忆 false', T.deepFlow() === 'auto' && lsStub.getItem('qc_deep_mode') === 'false');

/* 5. confirm 拒绝：开关回滚、状态不变（先给当前会话塞一条消息，才会走 confirm 分支） */
T.S.convs[0].msgs.push({ role: 'user', text: 'x' });
confirmRet = false;
q('#deepMode').checked = true;
q('#deepMode').onchange();
ok('拒绝后开关回滚', q('#deepMode').checked === false && T.deepFlow() === 'auto');

/* 6. 深度开关只在聊天页显示 */
T.switchTab('profile');
ok('档案页隐藏深度开关', q('#deepRow').classList.contains('hidden'));
T.switchTab('chat');
ok('切回聊天页显示深度开关', !q('#deepRow').classList.contains('hidden'));

/* 7. 流式中途切开关：newConv 被挡 → 开关回滚、流不变 */
T.S.streaming = true;
confirmRet = true;
q('#deepMode').checked = true;
q('#deepMode').onchange();
ok('流式中途切换被挡回滚', q('#deepMode').checked === false && T.deepFlow() === 'auto');
T.S.streaming = false;

/* 7b. 会话锚定（ADR-0049）：本场以问诊开过口 → 后续轮固定 consult，关按钮也不回退 */
T.newConv();
T.S.deepAllowed = true;
T.S.deepMode = false;                    // 用户这轮没点 DEEP
ok('新会话未问诊：deepFlow=auto', T.deepFlow() === 'auto', T.deepFlow());
const cva = T.curConv();
cva.flowLock = 'consult';                // 模拟 prepare 返回 flow=consult 后写入的锁
ok('锚定后关按钮仍 consult', T.deepFlow() === 'consult', T.deepFlow());
T.S.deepMode = true;                     // 开了也还是 consult（不冲突）
ok('锚定后开按钮仍 consult', T.deepFlow() === 'consult', T.deepFlow());
T.S.deepAllowed = false;                 // 急停也不解锚（形态整场不变）
ok('锚定后急停仍 consult', T.deepFlow() === 'consult', T.deepFlow());
T.S.deepAllowed = true;
T.S.deepMode = false;
T.newConv();                             // 新对话解除锚定
ok('新对话解除锚定 → auto', T.deepFlow() === 'auto', T.deepFlow());

/* 7c. 旧会话兜底（ADR-0049）：没有 flowLock、但有未收口的 conv.consult → 仍按 consult 续 */
const cvc = T.curConv();
cvc.consult = { round: 2, closed: false };
ok('旧问诊会话（无 flowLock）→ consult', T.deepFlow() === 'consult', T.deepFlow());
cvc.consult.closed = true;
ok('旧会话已收口且无锁 → auto', T.deepFlow() === 'auto', T.deepFlow());
T.newConv();

/* 8. 报告按钮按 flow 显隐（ADR-0045：direct 常显、问诊只在收口条显示；aiEl 输出 innerHTML） */
const mk = (m) => T.aiEl(Object.assign({ id: 'm', done: true, failed: false, kind: 'GENERAL', evidence: [], text: '测试回答' }, m)).innerHTML;
ok('direct 轮显示报告按钮', mk({ flow: 'direct' }).indexOf('生成规划报告') >= 0);
ok('consult 未收口不显示报告按钮', mk({ flow: 'consult' }).indexOf('生成规划报告') < 0);
ok('consult 收口条显示报告按钮', mk({ flow: 'consult', consultClosed: true }).indexOf('生成规划报告') >= 0);
ok('老会话无 flow 有 consult → 显示', mk({ consult: { round: 1, max_rounds: 12 } }).indexOf('生成规划报告') >= 0);
ok('报告补问气泡显示跳过按钮', mk({ reportAsk: true }).indexOf('跳过提问，直接生成报告') >= 0);

/* 9. 输入栏上方常驻报告入口（ADR-0045）：空会话隐藏；有回答后「由用户决定」——
      问诊中途也可点（走盘点补问），只有流式/生成中/补问等待这种技术态才禁用 */
const aiMsg = (extra) => Object.assign({
  id: 'a1', role: 'ai', agent: { id: 'learning', name: '学习指导师' },
  text: '一条回答', done: true, failed: false, streaming: false,
}, extra);
T.newConv();
T.S.msgs = [];
T.updateReportRowVisibility();
ok('空会话：入口隐藏', q('#reportRow').classList.contains('hidden'));
T.S.msgs = [aiMsg({ flow: 'direct' })];
T.updateReportRowVisibility();
ok('direct 会话聊完：入口出现且可点',
  !q('#reportRow').classList.contains('hidden') && q('#reportBtn').disabled === false);
T.S.msgs = [aiMsg({ flow: 'consult', consultClosed: false })];
const cv0 = T.curConv(); if (cv0) cv0.consult = { round: 2, closed: false };
T.updateReportRowVisibility();
ok('问诊未收口：入口仍可点（用户决定，不因未收口拦）',
  !q('#reportRow').classList.contains('hidden') && q('#reportBtn').disabled === false);
if (cv0) cv0.consult.closed = true;
T.updateReportRowVisibility();
ok('问诊收口后：入口可点',
  !q('#reportRow').classList.contains('hidden') && q('#reportBtn').disabled === false);
T.S.reporting = true;
T.updateReportRowVisibility();
T.S.streaming = true;
T.updateReportRowVisibility();
ok('流式中：入口禁用并说明',
  q('#reportBtn').disabled === true && q('#reportHint').textContent.indexOf('生成完后') >= 0);
T.S.streaming = false;
T.S.reporting = true;
T.updateReportRowVisibility();
ok('生成中：入口禁用并说明',
  q('#reportBtn').disabled === true && q('#reportHint').textContent.indexOf('正在生成') >= 0);
T.S.reporting = false;

/* ---------------- 输出 ---------------- */
setTimeout(() => {
  const bad = out.filter(x => !x.pass);
  out.forEach(x => console.log((x.pass ? '  ok   ' : '  FAIL ') + x.name + (x.pass || !x.extra ? '' : '  → ' + x.extra)));
  console.log('\n' + (out.length - bad.length) + '/' + out.length + ' 通过');
  process.exit(bad.length ? 1 : 0);
}, 60);
