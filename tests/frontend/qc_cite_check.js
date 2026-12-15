/* 角标重排 · 前端桩检查（零依赖，node qc_cite_check.js）
 *
 * 覆盖 2026-12-08 改动：后端角标是证据 id（检索剔除会留空洞），
 * 前端按正文首次出现顺序重排为 1..k，并且：
 *   1. 乱序角标按首次出现重排（[14][3][11] → [1][2][3]）
 *   2. 同一 id 重复出现用同一个号
 *   3. 没有官方链接的角标不显示、不占号（与既有产品口径一致）
 *   4. 「政策原文」的 markdown 链接不被当成角标
 *   5. 复制回答用的是重排后的文本
 * 真实 app.js 全量加载进最小 DOM 桩（同 qc_next_q_check.js 的做法）。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '..', '..', 'app.js'), 'utf8');

const nodes = new Map();
function makeEl(sel) {
  return {
    _sel: sel, innerHTML: '', textContent: '', value: '', style: {}, dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    appendChild() {}, addEventListener() {}, remove() {}, focus() {}, click() {},
    scrollIntoView() {}, scrollHeight: 0,
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
}
const q = (sel) => { if (!nodes.has(sel)) nodes.set(sel, makeEl(sel)); return nodes.get(sel); };

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval,
  URLSearchParams, AbortController, Promise, Math, Date, JSON,
  fetch: () => Promise.reject(new Error('offline（桩检查不打服务）')),
  confirm: () => true,
  location: { protocol: 'http:', search: '', href: 'http://127.0.0.1:8779/' },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  document: {
    title: '', body: { scrollHeight: 0 },
    querySelector: q, querySelectorAll: () => [],
    createElement: (t) => makeEl(t), getElementById: (id) => q('#' + id),
    addEventListener() {},
  },
  window: { scrollTo() {}, print() {}, addEventListener() {} },
};
sandbox.window.document = sandbox.document;
sandbox.globalThis = sandbox;

const EXPOSE = '\n;globalThis.__t = { md2html, renumberText };\n';
vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src + EXPOSE, sandbox, { filename: 'app.js' });

const T = sandbox.__t;
const out = [];
const ok = (name, cond, extra) => out.push({ pass: !!cond, name, extra: extra || '' });
const refs = { 3: 'https://a.example/3', 9: 'https://a.example/9', 11: 'https://a.example/11', 14: 'https://a.example/14' };

/* 1. 乱序角标按首次出现重排 */
{
  const html = T.md2html('广东[14]是 3+1+2[3]，计分见[11]。', refs);
  const nums = [...html.matchAll(/class="ref"[^>]*>\[(\d+)\]/g)].map((m) => m[1]);
  ok('乱序重排为 1..3', nums.join(',') === '1,2,3', JSON.stringify(nums));
}

/* 2. 同一 id 重复出现用同一个号 */
{
  const html = T.md2html('甲[3]乙[14]丙[3]。', refs);
  const nums = [...html.matchAll(/class="ref"[^>]*>\[(\d+)\]/g)].map((m) => m[1]);
  ok('重复 id 用同一个号', nums.join(',') === '1,2,1', JSON.stringify(nums));
}

/* 3. 没有官方链接的角标不显示、不占号 */
{
  const html = T.md2html('甲[2]乙[9]。', refs);
  ok('无链接角标消失', !/>\[2\]</.test(html), html);
  const nums = [...html.matchAll(/class="ref"[^>]*>\[(\d+)\]/g)].map((m) => m[1]);
  ok('无链接角标不占号（乙仍是 1）', nums.join(',') === '1', JSON.stringify(nums));
}

/* 4. 「政策原文」的 markdown 链接不被当成角标 */
{
  const html = T.md2html('- [国发〔2014〕35号](http://www.gov.cn/x.htm)', refs);
  ok('政策原文链接保持为链接', /class="lnk"/.test(html) && !/class="ref"/.test(html), html);
}

/* 5. 复制回答用重排后的文本 */
{
  const txt = T.renumberText('甲[14]乙[3]丙[2]。', refs);
  ok('复制文本已重排且剔除无链接角标', txt === '甲[1]乙[2]丙。', JSON.stringify(txt));
}

let fail = 0;
for (const r of out) {
  if (!r.pass) fail++;
  console.log((r.pass ? '  ✅ ' : '  ❌ ') + r.name + (r.pass ? '' : '：' + r.extra));
}
console.log('');
if (fail) {
  console.log('未通过 ' + fail + ' 项');
  process.exit(1);
}
console.log('全部通过（' + out.length + ' 项）');
// 桩里 fetch 永远 reject，app.js 的离线自动重连（startAutoRetry 的定时器）
// 会一直挂在事件循环上，node 进程退不出去（2026-12-11 实测：断言全过但
// 进程悬挂，批跑会卡死）。显式退出。
process.exit(0);
