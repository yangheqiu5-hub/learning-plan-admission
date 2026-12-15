/* 资料溯源面板 · 前端桩检查（零依赖，node qc_trace_check.js）
 *
 * 覆盖 2026-12-09 新增的「资料溯源」面板：
 *   1. 本地知识库作答：来源标「本地知识库」，引用数与正文角标一致
 *   2. 一段都没引用且资料不相关：标「模型通识」
 *   3. 联网补充后正文引用了官方网页：标「本地知识库 ＋ 联网补充」，带触发原因
 *   4. 只有联网、正文没引角标：标「联网检索（正文未标注）」
 *   5. 未入选的候选池单独折叠展示，入选证据不重复计入
 *   6. 生成中（streaming）不渲染面板；年级追问等无检索信息的消息不渲染
 * 真实 app.js 全量加载进最小 DOM 桩（同 qc_cite_check.js）。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '..', '..', 'app.js'), 'utf8');

function makeEl(tag) {
  return { tag, innerHTML: '', textContent: '', style: {}, dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    appendChild() {}, addEventListener() {}, remove() {}, focus() {}, click() {}, scrollIntoView() {} };
}
const nodes = new Map();
const q = (sel) => { if (!nodes.has(sel)) nodes.set(sel, makeEl(sel)); return nodes.get(sel); };

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval,
  URLSearchParams, AbortController, Promise, Math, Date, JSON, isFinite, Number, String, Array, Object, RegExp,
  fetch: () => Promise.reject(new Error('offline（桩检查不打服务）')),
  location: { protocol: 'http:', search: '', href: 'http://127.0.0.1:8779/' },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  document: {
    title: '', body: { scrollHeight: 0 },
    querySelector: q, querySelectorAll: () => [],
    createElement: (t) => makeEl(t), getElementById: (id) => q('#' + id), addEventListener() {},
  },
  window: { scrollTo() {}, print() {}, addEventListener() {} },
};
sandbox.window.document = sandbox.document;
sandbox.globalThis = sandbox;

const EXPOSE = '\n;globalThis.__t = { evPanel, evSrcTag, citedIdsIn, evKey };\n';
vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src + EXPOSE, sandbox, { filename: 'app.js' });

const T = sandbox.__t;
const out = [];
const ok = (name, cond, extra) => out.push({ pass: !!cond, name, extra: extra || '' });
const has = (html, s) => String(html || '').indexOf(s) >= 0;

const localEv = (id, title) => ({ id, title, section_title: title, file_name: title + '.md', content: '...', score: 0.47, web: false, chunk_id: 'c' + id });
const webEv = (id, title, tier) => ({ id, title, section_title: title, content: '...', score: null, web: true, tier, chunk_id: 'w' + id });

/* 1. 本地知识库作答 */
{
  const m = { role: 'ai', done: true, streaming: false, text: '北京没有开班人数下限 [1][3]。',
    evidence: [localEv(1, '8.2.1 先纠正一个前提'), localEv(2, '1.1 北京的制度定性'), localEv(3, '第5步 教学组织')],
    coverage: { pick: { mode: 'model', n: 3, answerable: 'partial', reason: '开班限制核心在8.2节' } } };
  const h = T.evPanel(m);
  ok('本地来源标签', has(h, '本地知识库') && !has(h, '联网'));
  ok('引用 2 段', has(h, '引用 2 段'), h.slice(0, 400));
  ok('相关性取挑证判定', has(h, '部分相关'));
  ok('挑证原因上屏', has(h, '开班限制核心在8.2节'));
  ok('已引用/入选状态区分', has(h, '已引用') && has(h, '入选·未引用'));
}

/* 2. 资料不相关、正文不引用 → 模型通识 */
{
  const m = { role: 'ai', done: true, streaming: false, text: '走班更考验自我管理能力。',
    evidence: [localEv(1, '3.5 计算训练'), localEv(2, '自然拼读学习方案')],
    coverage: { pick: { mode: 'rule', n: 2, answerable: 'no', reason: '资料不足' } } };
  const h = T.evPanel(m);
  ok('不相关标模型通识', has(h, '模型通识'), h.slice(0, 300));
  ok('不相关原因上屏', has(h, '不相关'));
}

/* 3. 联网补充（官方）被引用 */
{
  const m = { role: 'ai', done: true, streaming: false, text: '广东采用 3+1+2 [1][2]。',
    evidence: [localEv(1, '1.1 模式总览对比'), webEv(2, '广东省教育考试院 选科实施办法', 'official')],
    coverage: { pick: { mode: 'model', n: 1, answerable: 'partial' },
      web: { trigger: 'province-gap', n: 1, official: 1, unofficial: 0, unknown: 0 } },
    trace: [{ code: 'W-01', text: '联网检索补充 1 条（官方 1 / 非官方 0）｜触发=province-gap' }] };
  const h = T.evPanel(m);
  ok('本地＋联网合并标注', has(h, '本地知识库 ＋ 联网补充'));
  ok('联网条目带官方标签', has(h, '联网·官方'));
  ok('触发原因上屏', has(h, 'province-gap'));
  ok('摘要显示联网条数', has(h, '联网 1 条'));
}

/* 4. 只有联网、正文没引角标 */
{
  const m = { role: 'ai', done: true, streaming: false, text: '建议向学校确认。',
    evidence: [webEv(1, '某考试院通知', 'unofficial')],
    coverage: { pick: { mode: 'model', n: 1, answerable: 'no' }, web: { count: 1, official: 0, unofficial: 1, unknown: 0 } } };
  const h = T.evPanel(m);
  ok('联网未引用标注', has(h, '联网检索（正文未标注）'), h.slice(0, 300));
  ok('非官方标签', has(h, '联网·非官方'));
}

/* 5. 候选池单独折叠、入选不重复 */
{
  const m = { role: 'ai', done: true, streaming: false, text: '见 [1]。',
    evidence: [localEv(1, '第5步 教学组织')],
    pool: [{ id: 1, title: '第5步 教学组织', source: '第5步 教学组织.md', chunk_id: 'c1', score: 0.47 },
      { id: 9, title: '无关章节', source: '无关章节.md', chunk_id: 'c9', score: 0.31 },
      { id: 10, title: '无关章节（同文档另一段）', source: '无关章节.md', chunk_id: 'c10', score: 0.2 }],
    coverage: { pick: { mode: 'model', n: 1, answerable: 'partial' } } };
  const h = T.evPanel(m);
  ok('未入选候选按份折叠展示', has(h, '未入选候选资料 1 份'));
  ok('入选资料不重复列进候选', (h.match(/第5步 教学组织/g) || []).length === 1);
  ok('未入选的仍在候选里', has(h, '无关章节'));
  ok('同一文档多段只列一份', (h.match(/无关章节/g) || []).length === 1);
}

/* 6. 生成中/无检索信息不渲染 */
{
  const streaming = { role: 'ai', done: false, streaming: true, text: '', evidence: [localEv(1, 'a')], coverage: {} };
  ok('生成中不渲染', T.evPanel(streaming) === '');
  ok('无检索信息不渲染', T.evPanel({ role: 'ai', done: true, streaming: false, text: 'hi', evidence: [], coverage: {} }) === '');
  ok('年级追问不渲染', T.evPanel({ role: 'ai', gradeAsk: true, done: true, text: 'q', evidence: [localEv(1, 'a')] }) === '');
}

/* 7. 角标解析只认 [n] */
{
  const ids = T.citedIdsIn('甲 [1] 乙 [3][3] 丙');
  ok('角标解析去重', Object.keys(ids).sort().join(',') === '1,3', JSON.stringify(ids));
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
process.exit(0);
