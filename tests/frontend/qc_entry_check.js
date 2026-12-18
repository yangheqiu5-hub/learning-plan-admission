#!/usr/bin/env node
/* 智能体入口 · 前端桩检查（零依赖，node qc_entry_check.js）
 *
 * 覆盖 ADR-0085 前端面：health 下发 entry 列表与文案 → 空态两张入口卡片 →
 * 点进入口锁定 conv.entryId（上下文条 / 开场白 / 专属示例问题 / 占位提示）→
 * 换入口回通用空态 → 有消息时换入口新建会话并保留旧会话 → 对话记录标注入口。
 * 真实 app.js 全量加载进最小 DOM 桩（同 qc_deep_mode_check.js）；
 * 视觉部分仍需人工打开页面看。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '..', '..', 'app.js'), 'utf8');

const nodes = new Map();
const absent = new Set();
function makeEl(sel) {
  return {
    _sel: sel, innerHTML: '', textContent: '', value: '', placeholder: '', style: {}, dataset: {},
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
  if (!nodes.has(sel)) nodes.set(sel, makeEl(sel));
  return nodes.get(sel);
};
const qa = (sel) => [];

const lsStub = {
  _d: {},
  getItem(k) { return k in this._d ? this._d[k] : null; },
  setItem(k, v) { this._d[k] = String(v); },
  removeItem(k) { delete this._d[k]; },
};

const sandbox = {
  console,
  setTimeout, clearTimeout, setInterval, clearInterval,
  URLSearchParams, AbortController, Promise, Math, Date, JSON,
  fetch: () => Promise.reject(new Error('offline（桩检查不打服务）')),
  confirm: () => true,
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

const EXPOSE = '\n;globalThis.__t = { S, LS, applyHealth, curConv, curEntry, entryById, '
  + 'renderEntryUI, renderPresets, renderConvList, renderMsgs, enterEntry, switchEntry, '
  + 'newConv, initConvs, saveConv, updatePlaceholder, orderedEntries, openEntrySheet, '
  + 'closeEntrySheet, renderEntrySheet, renderEntrySheetList, aiEl, goEntrySwitch, forceEntryAnswer };\n';

vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src + EXPOSE, sandbox, { filename: 'app.js' });

const T = sandbox.__t;
const out = [];
const ok = (name, cond, extra) => out.push({ pass: !!cond, name, extra: extra || '' });

const HEALTH_ENTRIES = [
  { id: 'admission', name: '高中选科', desc: '选科组合 · 等级赋分', group: '选科与政策', featured: true,
    opening: '说说孩子的选科情况和目标方向。',
    examples: ['物理和化学要不要一起选？', '想学计算机怎么选科？', '赋分制怎么算？'] },
  { id: 'learning', name: '学科规划', desc: '学习方法 · 学科提升', group: '学科学习', featured: true,
    opening: '说说孩子哪一科最头疼。',
    examples: ['数学总粗心怎么办？', '单词背不住怎么安排？', '偏科怎么平衡？'] },
];
const HEALTH_UI = { hero_title: '孩子的学业规划，从这里开始', hero_sub: '高中选科 · 学科规划',
  or_text: '或者不分入口，直接提问（自动匹配专家）', all_label: '全部专家',
  sheet_title: '选择专家入口', search_placeholder: '搜索专家或领域…' };

/* 1. health 下发入口与文案 */
T.applyHealth({ app: { deep_mode: true }, llm: { ready: true }, rag: { enabled: true },
  auth: false, entries: HEALTH_ENTRIES, entry_ui: HEALTH_UI });
ok('S.entries 下发 2 个入口', T.S.entries.length === 2 && T.S.entries[0].id === 'admission');
ok('hero 标题用 config 文案', q('#heroTitle').textContent === HEALTH_UI.hero_title, q('#heroTitle').textContent);
ok('hero 副标题用 config 文案', q('#heroSub').textContent === HEALTH_UI.hero_sub, q('#heroSub').textContent);
ok('分隔文案用 config 文案', q('#entryOr').textContent === HEALTH_UI.or_text, q('#entryOr').textContent);

/* 2. 通用空态：两张卡片可见，上下文条隐藏 */
T.S.convs = [{ id: 'c1', title: '新对话', msgs: [], updatedAt: Date.now(), entryId: null }];
T.S.activeConvId = 'c1'; T.S.msgs = T.S.convs[0].msgs;
T.renderMsgs();
ok('空态渲染两张入口卡片',
  q('#entryCards').innerHTML.indexOf('高中选科') >= 0
  && q('#entryCards').innerHTML.indexOf('学科规划') >= 0
  && q('#entryCards').style.display === 'flex' && !q('#entryCards').classList.contains('multi'));
ok('仅 2 个常用入口时不显示「全部专家」按钮', q('#entryAll').style.display === 'none');
ok('通用空态：上下文条隐藏', q('#entryBar').style.display === 'none');
ok('通用空态：入口卡片外仍保留 hero', q('#chatEmpty .hero').style.display === 'block');

/* 3. 点进入口：锁定 entryId → 上下文条 / 开场白 / 专属示例问题 / 占位提示 */
T.enterEntry('admission');
ok('进入后会话记录 entryId=admission', T.curConv().entryId === 'admission', String(T.curConv().entryId));
ok('上下文条显示当前入口名',
  q('#entryBar').style.display === 'flex' && q('#entryBarName').textContent === '高中选科');
ok('入口开场白显示',
  q('#entryIntro').style.display === 'block' && q('#entryTitle').textContent === '高中选科'
  && q('#entryOpening').textContent === HEALTH_ENTRIES[0].opening);
ok('入口态隐藏卡片与 hero', q('#entryCards').style.display === 'none'
  && q('#chatEmpty .hero').style.display === 'none');
ok('示例问题切换为该入口 3 条',
  q('#presets').innerHTML.indexOf('物理和化学要不要一起选？') >= 0
  && q('#presets').innerHTML.indexOf('数学总粗心怎么办？') < 0,
  q('#presets').innerHTML.slice(0, 80));
ok('输入框占位提示入口名', q('#input').placeholder.indexOf('高中选科') >= 0, q('#input').placeholder);

/* 4. 换入口：空会话直接清 entryId 回通用卡片 */
T.switchEntry();
ok('换入口回通用空态', T.curConv().entryId === null
  && q('#entryBar').style.display === 'none' && q('#entryCards').style.display === 'flex');
ok('示例问题切回通用组',
  q('#presets').innerHTML.indexOf('物理和化学要不要一起选？') < 0
  && q('#presets').innerHTML.length > 10);

/* 5. 入口会话有消息：上下文条仍在，换入口新建会话并保留旧会话 */
const oldConv = { id: 'c2', title: '选科问题', msgs: [{ role: 'user', text: '物化要不要一起选' }],
  updatedAt: Date.now(), entryId: 'learning' };
T.S.convs.unshift(oldConv);
T.S.activeConvId = 'c2'; T.S.msgs = oldConv.msgs;
T.renderMsgs();
ok('有消息的入口会话仍显示上下文条（学科规划）',
  q('#entryBar').style.display === 'flex' && q('#entryBarName').textContent === '学科规划'
  && q('#chatEmpty').style.display === 'none');
const nConvsBefore = T.S.convs.length;
T.switchEntry();
ok('有消息时换入口新建通用会话、旧会话保留',
  T.S.convs.length === nConvsBefore + 1 && T.curConv().entryId === null
  && T.S.convs.some(c => c.id === 'c2' && c.entryId === 'learning'),
  String(T.S.convs.length));

/* 6. 对话记录标注入口归属 */
T.renderConvList();
ok('对话记录标注入口名（学科规划 · / 通用 ·）',
  q('#convList').innerHTML.indexOf('学科规划 · ') >= 0
  && q('#convList').innerHTML.indexOf('通用 · ') >= 0,
  q('#convList').innerHTML.slice(0, 160));

/* 7. newConv 无参默认不带动 entry（顶栏 + 新建） */
T.newConv();
ok('newConv() 无参 → entryId=null', T.curConv().entryId === null);
const beforeEntry = T.S.convs.length;
T.newConv('admission');
ok('newConv("admission") → entryId=admission', T.curConv().entryId === 'admission');

/* 8. 旧会话缺 entryId：initConvs 归一为 null */
lsStub.setItem('qc_convs', JSON.stringify({ activeId: 'old', list: [
  { id: 'old', title: '旧对话', msgs: [], updatedAt: 1 }] }));
T.initConvs();
ok('旧会话 entryId 归一为 null', T.curConv().entryId === null, String(T.curConv().entryId));
ok('缺 entries 的 health 不抛错（兼容旧服务/桩）',
  (() => { try { T.applyHealth({ app: { deep_mode: true }, llm: {}, rag: {}, auth: false });
    return Array.isArray(T.S.entries) && T.S.entries.length === 0; } catch (e) { return false; } })());

/* 9. 入口变多（6 个）：卡片区横向滑动渲染全部，featured 排前；≤8 个不显示全部专家按钮 */
const MANY = HEALTH_ENTRIES.concat([
  { id: 'career', name: '职业探索', desc: '专业与职业方向', group: '职业探索', featured: false,
    opening: '', examples: [] },
  { id: 'abroad', name: '留学咨询', desc: '海外申请与国际课程', group: '留学', featured: false,
    opening: '', examples: [] },
  { id: 'path', name: '升学路径', desc: '路径选择与节点日历', group: '升学路径', featured: false,
    opening: '', examples: [] },
  { id: 'talent', name: '特长培养', desc: '兴趣特长与赛事路径', group: '特长培养', featured: false,
    opening: '', examples: [] },
]);
T.applyHealth({ app: { deep_mode: true }, llm: {}, rag: {}, auth: false,
  entries: MANY, entry_ui: HEALTH_UI });
T.S.convs = [{ id: 'c9', title: '新对话', msgs: [], updatedAt: Date.now(), entryId: null }];
T.S.activeConvId = 'c9'; T.S.msgs = T.S.convs[0].msgs;
T.renderMsgs();
ok('多入口：卡片区渲染全部入口（横向滑动带）',
  q('#entryCards').innerHTML.indexOf('高中选科') >= 0
  && q('#entryCards').innerHTML.indexOf('职业探索') >= 0
  && q('#entryCards').innerHTML.indexOf('特长培养') >= 0,
  q('#entryCards').innerHTML.slice(0, 100));
ok('多入口：featured 排在前（高中选科/学科规划 在 职业探索 之前）',
  T.orderedEntries().map(e => e.id).join(',') === 'admission,learning,career,abroad,path,talent',
  T.orderedEntries().map(e => e.id).join(','));
ok('多入口：卡片容器 flex + multi 类（露出下一张提示可滑）',
  q('#entryCards').style.display === 'flex' && q('#entryCards').classList.contains('multi'));
ok('≤8 个入口：不显示「全部专家」按钮', q('#entryAll').style.display === 'none');

/* 10. 超过 8 个：出现「全部专家（N）」弹层（分组 + 搜索） */
const TEN = MANY.concat([
  { id: 'a1', name: '专家甲', desc: '测试领域甲', group: '其他', featured: false, opening: '', examples: [] },
  { id: 'a2', name: '专家乙', desc: '测试领域乙', group: '其他', featured: false, opening: '', examples: [] },
  { id: 'a3', name: '专家丙', desc: '测试领域丙', group: '其他', featured: false, opening: '', examples: [] },
  { id: 'a4', name: '专家丁', desc: '测试领域丁', group: '其他', featured: false, opening: '', examples: [] },
]);
T.applyHealth({ app: { deep_mode: true }, llm: {}, rag: {}, auth: false,
  entries: TEN, entry_ui: HEALTH_UI });
T.renderMsgs();
ok('>8 个入口：出现「全部专家（10）」按钮',
  q('#entryAll').style.display === 'flex' && q('#entryAll').textContent.indexOf('全部专家（10）') >= 0,
  q('#entryAll').textContent);
T.openEntrySheet();
ok('全部专家弹层打开', !q('#entrySheetMask').classList.contains('hidden'));
ok('弹层按分组渲染全部入口',
  q('#entrySheetList').innerHTML.indexOf('选科与政策') >= 0
  && q('#entrySheetList').innerHTML.indexOf('职业探索') >= 0
  && q('#entrySheetList').innerHTML.indexOf('留学') >= 0
  && q('#entrySheetList').innerHTML.indexOf('高中选科') >= 0
  && q('#entrySheetList').innerHTML.indexOf('专家甲') >= 0,
  q('#entrySheetList').innerHTML.slice(0, 120));
ok('弹层搜索框占位与标题来自 config',
  q('#entrySheet').innerHTML.indexOf('选择专家入口') >= 0
  && q('#entrySheet').innerHTML.indexOf('搜索专家或领域…') >= 0);
q('#entrySheetSearch').value = '留学';
q('#entrySheetSearch').oninput();
ok('弹层搜索过滤（输入「留学」只剩留学咨询）',
  q('#entrySheetList').innerHTML.indexOf('留学咨询') >= 0
  && q('#entrySheetList').innerHTML.indexOf('高中选科') < 0,
  q('#entrySheetList').innerHTML.slice(0, 120));
q('#entrySheetSearch').value = '不存在的专家';
q('#entrySheetSearch').oninput();
ok('弹层搜索无结果显示占位', q('#entrySheetList').innerHTML.indexOf('没有匹配的专家') >= 0);
T.closeEntrySheet();
ok('关闭弹层', q('#entrySheetMask').classList.contains('hidden'));

/* 11. 入口内他领域引导卡（ADR-0085 ① 方案 B）：渲染两个按钮 */
{
  T.applyHealth({ app: { deep_mode: true }, llm: { ready: true }, rag: { enabled: true },
    auth: false, entries: HEALTH_ENTRIES, entry_ui: HEALTH_UI });
  const m = { id: 'msw', role: 'ai', done: true, thinking: false, streaming: false,
    text: '这看起来是「学科规划」的问题。要切换到「学科规划」入口回答吗？',
    agent: { id: 'general', name: '成长罗盘规划助手' },
    safety: 'entry_switch', evidence: [], trace: [],
    entrySwitch: { from: 'admission', to: 'learning', to_name: '学科规划', question: '数学怎么学' } };
  const el = T.aiEl(m);
  ok('引导卡渲染「去学科规划入口」与「仍在这里问」按钮',
    el.innerHTML.indexOf('去「学科规划」入口') >= 0
    && el.innerHTML.indexOf('仍在这里问') >= 0,
    el.innerHTML.slice(-220));
}

/* 12. 升学政策入口 report:false：AI 气泡不出「生成规划报告」（2026-12-18） */
{
  const POL = { id: 'policy', name: '升学政策', desc: '幼升小、小升初、中考怎么报名',
    group: '升学政策', featured: true, report: false, opening: '说说孩子是哪个区。',
    examples: ['东城区幼升小怎么报名？'] };
  T.applyHealth({ app: { deep_mode: true }, llm: { ready: true }, rag: { enabled: true },
    auth: false, entries: [POL, ...HEALTH_ENTRIES], entry_ui: HEALTH_UI });
  const mkMsg = () => ({ id: 'mpol', role: 'ai', done: true, thinking: false, streaming: false,
    text: '东城区幼升小报名分三步 [1]。', agent: { id: 'policy', name: '升学政策' },
    flow: 'direct', evidence: [], trace: [] });
  const m = mkMsg();
  T.S.convs = [{ id: 'p1', title: '幼升小', entryId: 'policy', updatedAt: Date.now(), msgs: [m] }];
  T.S.activeConvId = 'p1'; T.S.msgs = T.S.convs[0].msgs;
  const el = T.aiEl(m);
  ok('升学政策入口：气泡不出「生成规划报告」', el.innerHTML.indexOf('生成规划报告') < 0,
    el.innerHTML.slice(-160));
  const m2 = mkMsg(); m2.agent = { id: 'admission', name: '高中选科' };
  T.S.convs = [{ id: 'a1', title: '选科', entryId: 'admission', updatedAt: Date.now(), msgs: [m2] }];
  T.S.activeConvId = 'a1'; T.S.msgs = T.S.convs[0].msgs;
  const el2 = T.aiEl(m2);
  ok('高中选科入口：气泡照常出「生成规划报告」', el2.innerHTML.indexOf('生成规划报告') >= 0,
    el2.innerHTML.slice(-160));
}

/* ---------------- 输出 ---------------- */
setTimeout(() => {
  const bad = out.filter(x => !x.pass);
  out.forEach(x => console.log((x.pass ? '  ok   ' : '  FAIL ') + x.name + (x.pass || !x.extra ? '' : '  → ' + x.extra)));
  console.log('\n' + (out.length - bad.length) + '/' + out.length + ' 通过');
  process.exit(bad.length ? 1 : 0);
}, 60);
