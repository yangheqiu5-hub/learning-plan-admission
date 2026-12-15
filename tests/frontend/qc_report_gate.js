#!/usr/bin/env node
/* 报告缺口三选一 · 前端桩检查（零依赖，node qc_report_gate.js）
 *
 * 背景（2026-12-03 用户投诉）：点「生成规划报告」→ 盘点发现缺口时，旧实现用原生
 * confirm()，且「取消」= 跳过补问直接生成，家长点了取消仍弹出报告。
 * 本检查锁定三条语义，防止回退：
 *   cancel → 完全不出报告（不请求 /api/report）
 *   skip   → 按现有信息直接生成（请求 /api/report 一次）
 *   fill   → 进入补问气泡，不生成
 * 另外断言该流程不再调用 confirm()（原生弹窗已换成页面内选择卡）。
 * 真实 app.js 全量加载进最小 DOM 桩（同 qc_deep_mode_check.js）；视觉仍需人工看页面。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '..', '..', 'app.js'), 'utf8');

/* ---------------- 最小 DOM 桩 ---------------- */
const nodes = new Map();
const registry = { rcOpts: [] };

function makeEl(sel) {
  const el = {
    _sel: sel, _html: '', textContent: '', value: '', style: {}, dataset: {},
    classList: {
      _s: new Set(['hidden']),
      add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
      toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    appendChild() {}, addEventListener() {}, remove() {}, focus() {}, click() {},
    scrollIntoView() {}, scrollHeight: 0, disabled: false,
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return this._html; },
    set(v) { this._html = String(v); if (sel === '#sheet') parseRcOpts(); },
  });
  return el;
}
/* 选择卡的按钮来自 app.js 写进 #sheet 的 HTML，这里按 data-k 还原成可点元素 */
function parseRcOpts() {
  const html = nodes.get('#sheet')._html;
  registry.rcOpts = [];
  const re = /data-k="([^"]+)"/g;
  let m;
  while ((m = re.exec(html))) {
    registry.rcOpts.push({ dataset: { k: m[1] }, onclick: null, click() { if (this.onclick) this.onclick(); } });
  }
}
const q = (sel) => {
  if (!nodes.has(sel)) nodes.set(sel, makeEl(sel));
  return nodes.get(sel);
};
const qa = (sel) => (sel.indexOf('.rc-opt') >= 0 ? registry.rcOpts : []);

const lsStub = {
  _d: {},
  getItem(k) { return k in this._d ? this._d[k] : null; },
  setItem(k, v) { this._d[k] = String(v); },
  removeItem(k) { delete this._d[k]; },
};

let confirmCalls = 0;
let fetchCalls = [];
let preparePayload = { asks: [{ label: '孩子现在几年级', rec: '高二' }], covered: 2, empty: 7, topic: '选科主线', round: 1 };
let reportPayload = { report: { title: '测试报告', body: '# 测试' } };

function fakeRes(obj) {
  return { ok: true, status: 200, json: async () => obj, text: async () => '' };
}
const fetchStub = async (url) => {
  fetchCalls.push(url);
  if (url.indexOf('/api/report/prepare') === 0) return fakeRes(preparePayload);
  if (url.indexOf('/api/report') === 0) return fakeRes(reportPayload);
  return fakeRes({});
};

const sandbox = {
  console,
  setTimeout, clearTimeout, setInterval, clearInterval,
  URLSearchParams, AbortController, Promise, Math, Date, JSON,
  fetch: fetchStub,
  confirm: () => { confirmCalls++; return true; },
  location: { protocol: 'http:', search: '', href: 'http://127.0.0.1:8779/' },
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

const EXPOSE = '\n;globalThis.__t = { S, LS, makeReport, askReportChoice, curConv, genReport, reportTarget };\n';
vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src + EXPOSE, sandbox, { filename: 'app.js' });

const T = sandbox.__t;
const out = [];
const ok = (name, cond, extra) => out.push({ pass: !!cond, name, extra: extra || '' });
const tick = (n) => new Promise(r => setTimeout(r, n || 0));

function seed() {
  // 一场有回答的直答会话：报告目标 = 最后一条已完成的 AI 回答
  const ai = { id: 'm1', role: 'ai', agent: { id: 'general', label: '通用' }, text: '回答正文', done: true, streaming: false, qid: 'q1', question: '中考体育多少分' };
  const conv = { id: 'c1', title: '测试会话', msgs: [{ id: 'u1', role: 'user', text: '中考体育多少分' }, ai], updatedAt: Date.now() };
  T.S.convs = [conv];
  T.S.activeConvId = 'c1';
  T.S.msgs = conv.msgs;
  T.S.online = true;
  T.S.reporting = false;
  T.S.reports = [];
  T.S.tab = 'chat';
  return ai;
}

(async () => {
  /* 0. 没有缺口时不该弹选择卡（直接进补问） */
  seed();
  preparePayload = { asks: [{ label: '孩子年级', rec: '高二' }], covered: 9, empty: 0, topic: 't', round: 1 };
  fetchCalls = []; confirmCalls = 0;
  await T.makeReport(T.reportTarget());
  await tick(10);
  ok('无缺口不弹选择卡', registry.rcOpts.length === 0, 'rcOpts=' + registry.rcOpts.length);

  /* 1. cancel：点了取消必须完全不出报告 */
  seed();
  preparePayload = { asks: [{ label: '孩子现在几年级', rec: '高二' }], covered: 2, empty: 7, topic: '选科主线', round: 1 };
  fetchCalls = []; confirmCalls = 0;
  const p1 = T.makeReport(T.reportTarget());
  await tick(10);
  const optCancel = registry.rcOpts.filter(o => o.dataset.k === 'cancel')[0];
  ok('弹出选择卡且含 cancel 项', !!optCancel, 'rcOpts=' + registry.rcOpts.map(o => o.dataset.k).join(','));
  ok('选择卡不再是原生 confirm', confirmCalls === 0, 'confirmCalls=' + confirmCalls);
  ok('遮罩已展开', !q('#sheetMask').classList.contains('hidden'));
  if (optCancel) optCancel.onclick();
  await p1; await tick(10);
  ok('cancel：未请求 /api/report', fetchCalls.filter(u => u === '/api/report').length === 0,
    fetchCalls.join(' | '));
  ok('cancel：报告列表仍为空', T.S.reports.length === 0, 'reports=' + T.S.reports.length);
  ok('cancel：未进入补问', !(T.S.msgs || []).some(m => m.reportAsk));
  ok('cancel：遮罩已收起', q('#sheetMask').classList.contains('hidden'));
  ok('cancel：报告锁已释放', T.S.reporting === false);

  /* 2. skip：按现有信息直接生成，请求 /api/report 一次 */
  seed();
  fetchCalls = [];
  const p2 = T.makeReport(T.reportTarget());
  await tick(10);
  const optSkip = registry.rcOpts.filter(o => o.dataset.k === 'skip')[0];
  ok('弹出选择卡且含 skip 项', !!optSkip);
  if (optSkip) optSkip.onclick();
  await p2; await tick(20);
  ok('skip：请求了 /api/report', fetchCalls.some(u => u === '/api/report'), fetchCalls.join(' | '));

  /* 3. fill：进入补问气泡，不直接生成 */
  seed();
  fetchCalls = [];
  const p3 = T.makeReport(T.reportTarget());
  await tick(10);
  const optFill = registry.rcOpts.filter(o => o.dataset.k === 'fill')[0];
  ok('弹出选择卡且含 fill 项', !!optFill);
  if (optFill) optFill.onclick();
  await p3; await tick(20);
  ok('fill：未请求 /api/report', fetchCalls.filter(u => u === '/api/report').length === 0,
    fetchCalls.join(' | '));
  ok('fill：出现报告补问气泡', (T.S.msgs || []).some(m => m.reportAsk));
  ok('fill：会话记 pending', !!(T.curConv().report && T.curConv().report.pending));

  /* 汇总 */
  const fail = out.filter(x => !x.pass);
  out.forEach(x => console.log((x.pass ? '  ok   ' : '  FAIL ') + x.name + (x.extra ? '   [' + x.extra + ']' : '')));
  console.log('');
  console.log((out.length - fail.length) + '/' + out.length + ' 通过');
  process.exit(fail.length ? 1 : 0);
})();
