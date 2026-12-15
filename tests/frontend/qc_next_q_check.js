#!/usr/bin/env node
/* 「下一步可以问」推荐问题 · 前端桩检查（零依赖，node qc_next_q_check.js）
 *
 * 覆盖 ADR-0050：
 *   1. chip 切句不再残留收尾引号（真实案例：「…算的？」→ 无孤立 ］）
 *   2. 多问连写不留脏字符（「」「 混进 chip 文本）
 *   3. 固定渲染 3 个：多写截断，少于 3 个不补
 *   4. 非问句内容（政策原文清单）不丢
 * 真实 app.js 全量加载进最小 DOM 桩（同 qc_profile_check.js 的做法）。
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

const EXPOSE = '\n;globalThis.__t = { md2html, nextQChips, splitFootNote };\n';
vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src + EXPOSE, sandbox, { filename: 'app.js' });

const T = sandbox.__t;
const out = [];
const ok = (name, cond, extra) => out.push({ pass: !!cond, name, extra: extra || '' });

/* 把 chip 转好的 html 拆成「chips 正文之外的部分」和「chip 文本列表」 */
function split(html) {
  const chips = [...html.matchAll(/data-q="([^"]*)"/g)].map((m) => m[1]);
  const rest = html.replace(/<div class="next-qs">[\s\S]*$/, '').replace(/<[^>]+>/g, '').trim();
  return { chips, rest };
}

/* 1. 真实案例（2026-12-07 家长会话原文）：整句被「」包着，问号后不该留孤立 ］ */
{
  const md = '## 下一步可以问\n\n「小学三到六年级累计课外阅读量 45 万和 145 万字，是按什么口径算的？」';
  const { chips, rest } = split(T.nextQChips(T.md2html(md, [])));
  ok('真实案例：无孤立收尾引号', rest === '下一步可以问', JSON.stringify(rest));
  ok('真实案例：出 1 个 chip', chips.length === 1, String(chips.length));
  ok('真实案例：chip 文本不带「」', chips.every((c) => !/[」「]/.test(c)), JSON.stringify(chips));
}

/* 2. 多问连写：旧实现会切出「」「问题二…？ 这种脏 chip */
{
  const md = '## 下一步可以问\n\n「问题一怎么做？」「问题二怎么算？」';
  const { chips } = split(T.nextQChips(T.md2html(md, [])));
  ok('多问连写：2 个 chip', chips.length === 2, String(chips.length));
  ok('多问连写：无脏字符', chips.every((c) => !/[」「『』]/.test(c)), JSON.stringify(chips));
  ok('多问连写：问句完整', chips[0] === '问题一怎么做？' && chips[1] === '问题二怎么算？', JSON.stringify(chips));
}

/* 3. 固定 3 个：多写截断 */
{
  const md = '## 下一步可以问\n\n「问题一？」「问题二？」「问题三？」「问题四？」「问题五？」';
  const { chips } = split(T.nextQChips(T.md2html(md, [])));
  ok('五问只渲染 3 个', chips.length === 3, String(chips.length));
  ok('截断保留前三个', chips.join('|') === '问题一？|问题二？|问题三？', JSON.stringify(chips));
}

/* 4. 少于 3 个不补 */
{
  const md = '## 下一步可以问\n\n「只有这一问？」';
  const { chips } = split(T.nextQChips(T.md2html(md, [])));
  ok('一问不补齐成 3 个', chips.length === 1, String(chips.length));
}

/* 5. 非问句内容不丢（政策原文清单一类），且代码追加的提醒/政策原文要排在
   「下一步可以问」标题之前：正文 → 提醒 → 政策原文 → 下一步可以问（标题+chips） */
{
  const md = '## 下一步可以问\n\n「A 问题？」\n\n**选科与专业就业提醒**：选科决定你能报哪些专业。\n\n'
    + '---\n\n**政策原文（可点开核对）**\n- [文件](https://www.example.gov.cn/x)\n';
  const { chips, rest } = split(T.nextQChips(T.md2html(md, [])));
  ok('非问句正文保留', rest.indexOf('政策原文') >= 0 && rest.indexOf('提醒') >= 0, JSON.stringify(rest));
  ok('提醒/政策原文排在「下一步可以问」标题前',
     rest.indexOf('提醒') < rest.indexOf('下一步可以问')
     && rest.indexOf('政策原文') < rest.indexOf('下一步可以问'), JSON.stringify(rest));
  ok('非问句不影响 chip 数', chips.length === 1, String(chips.length));
}

/* 6. 无这一章：原样返回 */
{
  const html = T.md2html('## 别的章\n\n正文。', []);
  ok('无该章时原样返回', T.nextQChips(html) === html);
}

/* 7. 政策原文区块不得被当成免责脚注（2026-12-11 语料 2.8 实测：
   只有 1 条链接时整块 <180 字，被脚注逻辑吞掉 → esc() 纯文本上屏，
   **…** 和 markdown 链接原样露出、不可点） */
{
  const tail = '---\n\n**政策原文（可点开核对）**\n'
    + '- [选考科目 - 广西师范大学本科招生网](https://bkzs.gxnu.edu.cn/pg/jh/xkkm.php?KL=2)\n\n'
    + '> **说明**：本次答案由 AI 检索资料生成，涉及相关政策的判断请以当年官方公布为准。';
  const r = T.splitFootNote('## 给您的提醒\n\n正文。\n\n' + tail);
  ok('政策原文区块不被当脚注', r.foot === '' && r.body.indexOf('政策原文') >= 0,
     JSON.stringify(r));
  const r2 = T.splitFootNote('正文。\n\n---\n\n仅供参考，具体以当年官方公布为准。');
  ok('纯文本免责尾段仍拆成脚注', r2.foot.indexOf('仅供参考') >= 0,
     JSON.stringify(r2));
}

let fail = 0;
out.forEach((r) => {
  if (!r.pass) fail++;
  console.log((r.pass ? '  ok   ' : '  FAIL ') + r.name + (r.extra ? '  ← ' + r.extra : ''));
});
console.log('\n' + (out.length - fail) + '/' + out.length + ' 通过');
process.exit(fail ? 1 : 0);
