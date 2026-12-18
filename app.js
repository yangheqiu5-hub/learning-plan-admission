/* 成长罗盘 · 高中选科规划助手 —— 前端逻辑
   与 server.py 通过同源 /api 通信；未起服务时给出明确引导。 */

const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));

// synced 之前漏了 key，load(LS.synced) 读的是 localStorage 里名为 "undefined" 的键，
// 结果第一次同步后本地缓存就再也不会被服务端覆盖。补上真实键名。
const LS = { profile: 'qc_profile', sessions: 'qc_sessions', reports: 'qc_reports',
             convs: 'qc_convs', synced: 'qc_synced', nudgeSeen: 'qc_nudge_seen',
             token: 'qc_token', phone: 'qc_phone', syncedAcc: 'qc_synced_acc',
             deepMode: 'qc_deep_mode' };

const S = {
  health: null,
  profile: { activeId: null, children: [] },
  convs: [],
  activeConvId: null,
  msgs: [],
  reports: [],
  streaming: false,
  online: false,
  pending: null,
  token: null,   // 轻账号令牌（lan-share 02）：null = 未登录/本地单人模式
  phone: null,
  tab: 'chat',        // 当前视图（deep-row 只在聊天页显示）
  deepMode: false,    // DEEP 开关（ADR-0036）：按整场对话生效，localStorage 记忆
  deepAllowed: true,  // 急停（app.deep_mode=false）时置 false：入口隐藏、一律按 auto
  reporting: false,   // 报告生成/盘点中（ADR-0045）：入口按钮隐藏，防重复触发
  entries: [],        // 智能体入口列表（ADR-0085，/api/health 下发：id/name/desc/opening/examples）
  entryUi: {},        // 首页入口文案（hero_title/hero_sub/or_text，config 热改）
};

const AGENT_COLOR = {
  learning: '#1d5b87', admission: '#0f6e56', talent: '#7a4b8f',
  abroad: '#1a5f7a', career: '#8a5a12', general: '#5e6e7e',
};

/* 等待小文案（WorkBuddy 同款做法）：检索/思考期间每 3 秒换一句，让家长知道「没卡住」。
   口径：全部生活化，不出现检索/生成/模型这类技术词；用户是孩子和家长。 */
const WORK_LINES = [
  '正在翻书找资料…',
  '先别急，我在认真想…',
  '正在把资料核对一遍…',
  '马上就好，正在组织语言…',
  '让我把思路再理一理…',
  '正在查证数字，怕说错…',
  '快好了，再等我一下…',
  '正在想怎么讲最清楚…',
  '有点复杂，我再仔细看看…',
  '这就来，先把依据找齐…',
  /* 详细版要排周表、核章节，耗时比普通回答长（ADR-0059）：两句口径两可——
     检索/思考/排计划场景都成立，不出现「排计划」字眼避免普通回答场景违和。 */
  '这份内容多，我仔细一点…',
  '正在逐条核对，不着急…',
];

function pickWorkLine(prev) {
  let s = WORK_LINES[(Math.random() * WORK_LINES.length) | 0];
  if (s === prev) s = WORK_LINES[(WORK_LINES.indexOf(s) + 1) % WORK_LINES.length];
  return s;
}

/* 全局轮换器：只改等待中的文案节点，不重绘整条消息——与 patchAi 增量重绘互不干扰。
   DOM 桩里 $$('.work-text') 为空数组，空转无副作用。 */
setInterval(function () {
  $$('.work-text').forEach(function (el) {
    if (el._fading) return;
    el._fading = true;
    el.style.opacity = '0';
    setTimeout(function () {
      el.textContent = pickWorkLine(el.textContent);
      el.style.opacity = '1';
      el._fading = false;
    }, 260);
  });
}, 3000);

const PRESETS = [
  { q: '写作业坐不住，一会儿喝水、一会上厕所，怎么办？', tip: '学习习惯 · 会先追问细节' },
  { q: '孩子三年级数学总粗心，会做的题也做错', tip: '学习方法 · 信息够，直接作答' },
  { q: '2027 年北京小升初政策有什么变化？', tip: '升学政策 · 会触发时效校验' },
  { q: '五年级想走科技特长生路线，怎么规划？', tip: '特长发展 · 与档案冲突时会提示' },
];

/* 预设问题按学段分组：同一个问题换个年级就不成立（三年级粗心 vs 高一选科），
   空白页那四个建议要跟着档案里的年级走，换了孩子/年级立刻换一组（2026-11-30）。
   年级取值与下面 GRADES 完全一致：幼儿园三档 + 一至六年级 + 初一至高三。 */
const PRESET_GROUPS = {
  kinder: [
    { q: '上小学前要不要提前学拼音和 20 以内加减法？', tip: '幼小衔接 · 会先问基础' },
    { q: '孩子坐不住，上小学会不会跟不上？', tip: '学习习惯 · 会先追问细节' },
    { q: '想给孩子报兴趣班，怎么判断是真喜欢还是一时新鲜？', tip: '兴趣发现 · 会给观察方法' },
    { q: '幼升小要不要择校，摇号和学区房怎么权衡？', tip: '升学政策 · 会触发时效校验' },
  ],
  primary_low: [
    { q: '写字慢、作业磨到很晚，先抓速度还是先抓工整？', tip: '学习习惯 · 会先追问细节' },
    { q: '口算总出错，是练得不够还是习惯问题？', tip: '学习方法 · 信息够，直接作答' },
    { q: '小学低年级要不要报奥数？', tip: '兴趣与特长 · 会先看基础' },
    { q: '孩子被同学起外号不愿意上学，家长怎么介入？', tip: '同伴关系 · 会给沟通话术' },
  ],
  primary_mid: [
    { q: '数学总粗心，会做的题也做错，怎么办？', tip: '学习方法 · 会先追问细节' },
    { q: '刚学写作文，孩子没话说，怎么引导？', tip: '语文方法 · 会给操作步骤' },
    { q: '英语要不要开始系统学语法，还是继续磨听说？', tip: '英语规划 · 会先看现状' },
    { q: '孩子说讨厌某个老师，连带不喜欢那门课，怎么处理？', tip: '师生关系 · 会给沟通话术' },
  ],
  primary_high: [
    { q: '孩子想走科技特长生路线，怎么规划？', tip: '特长发展 · 与档案冲突时会提示' },
    { q: '六年级小升初，摇号、派位、择校该怎么排优先级？', tip: '升学政策 · 会触发时效校验' },
    { q: '小学高年级数学开始掉队，先补基础还是提前学初中？', tip: '学习方法 · 会先追问细节' },
    { q: '孩子刷短视频说好 20 分钟停不下来，规则怎么定才执行得下去？', tip: '习惯养成 · 会给执行方案' },
  ],
  junior: [
    { q: '初中成绩从班级前列掉到中游，问题出在哪？', tip: '学段适应 · 会先追问细节' },
    { q: '孩子说物理、化学听不懂，先补哪一科？', tip: '学科方法 · 信息够，直接作答' },
    { q: '中考指标到校和统招怎么选更稳？', tip: '升学政策 · 会触发时效校验' },
    { q: '孩子开始叛逆，说什么都顶嘴，家长怎么开口？', tip: '亲子沟通 · 会给沟通话术' },
  ],
  senior: [
    { q: '选科，物理和化学要不要一起选？', tip: '选科规划 · 会结合档案与目标专业' },
    { q: '新高考赋分制怎么算，选哪几科更占优势？', tip: '选科政策 · 会触发时效校验' },
    { q: '孩子想学计算机，选科和专业方向怎么提前规划？', tip: '职业规划 · 会先追问兴趣与成绩' },
    { q: '成绩波动大，是方法问题还是心态问题？', tip: '学习状态 · 会先追问细节' },
  ],
  senior3: [
    { q: '强基计划和综合评价，哪条路更适合我家孩子？', tip: '升学路径 · 会先看成绩与奖项' },
    { q: '高考志愿填报，专业优先还是学校优先？', tip: '志愿规划 · 会先追问目标与分数' },
    { q: '高三模考成绩起伏，最后半年怎么安排复习节奏？', tip: '备考方法 · 会给阶段计划' },
    { q: '孩子想报计算机但分数可能够不上，有哪些替代专业？', tip: '职业与专业 · 会结合就业与分数' },
  ],
  general: [
    { q: '写作业坐不住，一会儿喝水、一会上厕所，怎么办？', tip: '学习习惯 · 会先追问细节' },
    { q: '孩子成绩忽上忽下，怎么找到真正的原因？', tip: '学习方法 · 会先追问细节' },
    { q: '今年孩子这一届的升学政策有什么变化？', tip: '升学政策 · 会触发时效校验' },
    { q: '想给孩子规划特长路线，从哪一步开始？', tip: '特长发展 · 与档案冲突时会提示' },
  ],
};

/* 年级 → 预设分组。档案里的年级是下拉选的，值域就是 GRADES，用字面量对得上即可，
   不做模糊匹配（「小三」「3 年级」这类自由文本不进档案）。 */
function presetBand(grade) {
  const g = String(grade || '');
  if (g.indexOf('幼儿园') === 0) return 'kinder';
  if (g === '一年级' || g === '二年级') return 'primary_low';
  if (g === '三年级' || g === '四年级') return 'primary_mid';
  if (g === '五年级' || g === '六年级') return 'primary_high';
  if (g === '初一' || g === '初二' || g === '初三') return 'junior';
  if (g === '高一' || g === '高二') return 'senior';
  if (g === '高三') return 'senior3';
  return 'general';
}

/* 空态欢迎语里的学段描述：同一句「正是习惯和方向一起打底」在高三和幼儿园都不成立 */
function gradePhrase(grade) {
  return {
    kinder: '正是养成作息和专注力的阶段',
    primary_low: '正是养习惯、打基础的时候',
    primary_mid: '正是习惯固化、开始分化的阶段',
    primary_high: '正是小升初前打底、找方向的阶段',
    junior: '正是课程加码、学习方法吃劲的时候',
    senior: '正是选科定向的时候',
    senior3: '正是冲刺和定方向的时候',
    general: '正是打基础、找方向的时候',
  }[presetBand(grade)] || '';
}

/* ---------------- 基础工具 ---------------- */
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function save(key, val) { try { localStorage.setItem(key, JSON.stringify(val)); } catch (e) {} }
function load(key, def) { try { const v = localStorage.getItem(key); return v ? JSON.parse(v) : def; } catch (e) { return def; } }
function uid() { return 'm' + Date.now().toString(36) + Math.random().toString(36).slice(2, 5); }

let toastTimer = null;
function toast(msg) {
  const t = $('#toast');
  t.textContent = msg; t.classList.add('on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('on'), 2200);
}

/* 轻账号令牌头（lan-share 02）：所有请求统一走这里——api() 与流式 fetch 共用，
   漏一处就是「登录一切正常、点发送 401」（code-review P0-1 实测教训） */
function authHeaders() {
  return S.token ? { 'X-QC-Token': S.token } : {};
}

/* DEEP（ADR-0036 + ADR-0049）：请求级 flow。
   - 默认（不点按钮）= auto → 后端按 intent.consult.default_mode 判（off=直接答）；
   - 点了按钮 = consult；
   - 会话锚定（ADR-0049 拍板）：本场对话一旦以问诊形态开过口，后续轮一律 consult，
     中途关按钮不回退——避免同一场对话中途从多轮问诊翻转成单轮直答、报告版本错乱。
   三个请求（prepare / chat / report）必须带同一个值，漏一处就是两端分叉。 */
function deepFlow() {
  const conv = curConv();
  if (conv) {
    if (conv.flowLock === 'consult') return 'consult';
    // 旧会话兜底（本次改动前建的问诊会话只有 conv.consult、没有 flowLock）：
    // 未收口的问诊会话按 consult 续，避免刷新/切回后中途翻成直答。
    if (conv.consult && !conv.consult.closed) return 'consult';
  }
  return (S.deepAllowed !== false && S.deepMode) ? 'consult' : 'auto';
}

/* 深度开关行的可见性 = 允许深度 && 在聊天页；急停/切页都会收敛到这里 */
function updateDeepRowVisibility() {
  const row = $('#deepRow'), box = $('#deepMode');
  const show = S.deepAllowed !== false && S.tab === 'chat';
  if (row) row.classList.toggle('hidden', !show);
  if (box) box.checked = S.deepAllowed !== false && S.deepMode;
}

/* 报告入口（ADR-0045）：输入栏上方常驻按钮，报告对象 = 本会话最后一条可报告的 AI 回答。
   口径（2026-12-03 按原始需求修正）：「是否生成报告**由用户决定**」——只要有回答就可点，
   不因问诊是否收口而拦。问诊中途点 → 走盘点补问（缺什么问什么）→ 生成；
   问诊已收口 → 直连生成（已问够，不再盘点）。
   只在这三种「技术上点不了」的状态禁用并说明原因：
   - 流式中 / 报告生成中 / 补问等待中 */
function reportTarget() {
  // S.msgs 是当前会话的实时数组（curConv().msgs 与它同引用；新会话未挂载时以 S.msgs 为准）
  const msgs = S.msgs && S.msgs.length ? S.msgs : ((curConv() || {}).msgs || []);
  for (let i = msgs.length - 1; i >= 0; i--) {
    const m = msgs[i];
    if (m.role === 'ai' && m.done && !m.failed && !m.streaming
        && m.text && m.agent && !m.reportAsk && !m.safety) return m;
  }
  return null;
}

/* 入口是否允许出报告（2026-12-18）：app.entries.<id>.report=false 的入口
   （升学政策）只做政策问答，不显示「生成规划报告」的气泡按钮与常驻按钮。
   通用入口/未配置的入口照旧（缺省 true）。 */
function entryAllowsReport() {
  const conv = curConv();
  const eid = (conv && conv.entryId) || '';
  if (!eid) return true;
  const ent = (S.entries || []).find(e => e.id === eid);
  return !(ent && ent.report === false);
}

// 返回 {show, enabled, hint}：显隐与状态由调用方渲染，避免逻辑散在 DOM 操作里
function reportRowState() {
  const conv = curConv();
  const target = reportTarget();
  if (S.tab !== 'chat' || !target) return { show: false, enabled: false, hint: '' };
  if (!entryAllowsReport()) return { show: false, enabled: false, hint: '' };
  if (S.streaming) return { show: true, enabled: false, hint: '回答生成完后可生成报告' };
  if (S.reporting) return { show: true, enabled: false, hint: '报告正在生成…' };
  if (conv && conv.report && conv.report.pending)
    return { show: true, enabled: false, hint: '回答完报告补问后即可生成' };
  // 问诊中途也可点：盘点会问出九板块还缺什么，答完或跳过就出报告
  return { show: true, enabled: true, hint: '把这场的问答整理成规划报告' };
}

function updateReportRowVisibility() {
  const row = $('#reportRow');
  if (!row) return;
  const st = reportRowState();
  row.classList.toggle('hidden', !st.show);
  const btn = $('#reportBtn');
  const hint = $('#reportHint');
  if (btn) btn.disabled = !st.enabled;
  if (hint) hint.textContent = st.hint;
}

function bindReportBtn() {
  const b = $('#reportBtn');
  if (!b) return;
  b.onclick = () => {
    const st = reportRowState();
    if (!st.enabled) { if (st.hint) toast(st.hint); return; }
    const m = reportTarget();
    if (!m) { toast('先问一个问题，再生成报告'); return; }
    makeReport(m);
  };
}

/* 开关按整场对话生效：已经聊过就提示重开新对话，避免上下文与报告归属混乱 */
function bindDeepMode() {
  const box = $('#deepMode');
  if (!box) return;
  box.checked = (S.deepAllowed !== false) && S.deepMode;
  box.onchange = () => {
    const want = box.checked;
    const cur = curConv();
    if (cur && (cur.msgs || []).length) {
      if (!confirm('DEEP 按整场对话生效，切换会重开新对话。继续？')) { box.checked = !want; return; }
      const prevId = S.activeConvId;
      newConv();
      // 正在生成时 newConv 会拒绝切换——开关跟着回滚，不许中途改流
      if (S.activeConvId === prevId) { box.checked = !want; return; }
    }
    S.deepMode = want;
    save(LS.deepMode, want);
    toast(want ? '已开启 DEEP：先问后答，收口后可生成规划报告' : '已切回直接回答');
  };
}

async function api(path, body, signal) {
  const res = await fetch(path, {
    method: body ? 'POST' : 'GET',
    headers: Object.assign({ 'Content-Type': 'application/json' }, authHeaders()),
    body: body ? JSON.stringify(body) : undefined,
    signal: signal || undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (e) { data = {}; }
  if (res.status === 401) {
    // 令牌失效（账号被清/服务端重置）：清本地登录态弹登录页（lan-share 02）
    S.token = null; save(LS.token, null);
    showLogin();
    throw new Error(data.message || '登录已过期，请重新登录');
  }
  if (!res.ok) throw new Error(data.message || data.error || '请求失败（' + res.status + '）');
  return data;
}

function activeChild() {
  const kids = S.profile.children || [];
  if (!kids.length) return null;
  return kids.find(k => k.id === S.profile.activeId) || kids[0];
}

function childBrief(c) {
  if (!c) return '未建档';
  const loc = (c.province || '') + (c.city || '') + (c.district || '');
  return [c.grade, loc].filter(Boolean).join('｜') || '档案待完善';
}

/* ---------------- 档案写回 ---------------- */
/* 服务端把「问题里提到的 / 表单里填的」作为 patch 返回，在这里落到孩子档案上，下次不再追问 */
/* ---------------- 启动 ---------------- */
async function boot() {
  S.profile = load(LS.profile, { activeId: null, children: [] });
  S.token = load(LS.token, null);
  S.phone = load(LS.phone, null);
  S.reports = load(LS.reports, []);
  S.deepMode = !!load(LS.deepMode, false);
  initConvs();

  if (!S.profile.children.length) {
    // 不再自动造「示例孩子（三年级 / 海淀）」。一份假档案会被当成真实事实注入回答，
    // 曾导致「问高一插班，答案通篇香港新加坡」。空着让家长自己填，比填假的好。
    const kid = {
      id: 'k' + Date.now().toString(36), name: '', gender: '', role: '',
      grade: '', province: '', city: '', district: '',
      intention: { schoolType: '', school: '', interest: '', goal: '', goalOther: '',
                   awards: '', invest: '', country: '' },
      potential: '', demo: false, learned: {},
    };
    S.profile = { activeId: kid.id, children: [kid] };
    save(LS.profile, S.profile);
  }
  if (!S.profile.activeId) S.profile.activeId = S.profile.children[0].id;

  await connect(true);
  bindDeepMode();
  bindReportBtn();

  renderKidChip();
  renderPresets();
  renderMsgs();
  renderEntryUI();
  updateReportRowVisibility();
  renderProfile();
  renderReports();
  updatePlaceholder();

  // 档案完善引导（2026-11-25）：刚登录（新账号）必弹；从没弹过的也弹一次。
  // 选了「稍后填」记入 LS.nudgeSeen 不再弹窗，但横幅 + 每次提问的提醒不撤。
  // 登录页正盖着的时候不叠弹窗（登录后 reload 会带标记再来一遍）。
  let justLogged = false;
  try { justLogged = sessionStorage.getItem('qc_just_logged_in') === '1'; } catch (e) {}
  updateNudge();
  // 本机回环免登录（2026-11-27）：health.local=true 时本机不弹登录页
  const needLogin = !!(S.health && S.health.auth && !S.health.local && !S.token);
  if (!needLogin && !profileReady() && S.online && (justLogged || !load(LS.nudgeSeen, false))) {
    setTimeout(showProfileNudge, 300);
  }
}

/* ---------------- 连接本地服务 ---------------- */
function applyHealth(h) {
  S.health = h; S.online = true;
  // 智能体入口（ADR-0085）：列表与文案随 health 下发；缺字段（旧服务/测试桩）按空处理
  S.entries = Array.isArray(h.entries) ? h.entries : [];
  S.entryUi = (h.entry_ui && typeof h.entry_ui === 'object') ? h.entry_ui : {};
  applyEntryCopy();
  // DEEP（ADR-0036）：app.deep_mode=false 为急停——入口隐藏，后端也会把 consult 按 auto
  S.deepAllowed = !(h.app && h.app.deep_mode === false);
  updateDeepRowVisibility();
  const badge = $('#modeBadge');
  const llmOn = h.llm && h.llm.ready;
  const ragOn = h.rag && h.rag.enabled;
  const onFallback = llmOn && h.llm.active === 'fallback';
  if (onFallback) { badge.textContent = '备用'; badge.title = '主模型故障，正在用备用模型'; badge.className = 'badge mock'; }
  else if (llmOn && ragOn) { badge.textContent = '在线'; badge.title = '模型 + 知识库均已接入'; badge.className = 'badge'; }
  else if (llmOn) { badge.textContent = '模型'; badge.title = '仅接入模型，未连接知识库'; badge.className = 'badge'; }
  else if (ragOn) { badge.textContent = '知识库'; badge.title = '仅连接知识库，未接入模型'; badge.className = 'badge mock'; }
  else { badge.textContent = '模拟'; badge.title = '未接入模型与知识库，使用内置示例'; badge.className = 'badge mock'; }
  if (h.app) {
    // 品牌名一律来自 config.app（name + subtitle），副标题不在前端写死：
    // 否则改 config 只改了页面里的名字，窗口标题还留着旧副标题。
    if (h.app.name) {
      $('#appName').textContent = h.app.name;
      document.title = h.app.name + (h.app.subtitle ? ' · ' + h.app.subtitle : '');
    }
    const sub = $('#appSub');
    if (sub && h.app.subtitle) sub.textContent = h.app.subtitle;
  }
}

function setBadgeOff() {
  const badge = $('#modeBadge');
  if (badge) { badge.textContent = '未连接'; badge.title = '本地服务未响应'; badge.className = 'badge off'; }
}

/* ---------------- 服务重启 → 原地刷新这一页（不新开窗口） ----------------
   痛点（2026-12-03 用户提）：以前每重启一次服务就多弹一个网页，攒一排重复窗口。
   做法：服务端 /api/ui/ping 回 boot_id（每次起进程换一个）。这一页每 4 秒读一次，
   服务端同时凭这个请求记「这页还开着」的心跳，重启后就不再开新窗口：
     · boot_id 变了  = 服务重启过 → 直接 location.reload()，用回同一页同一个窗口；
     · 正在生成回答/报告时不刷（会打断这轮输出），等它结束后的下一拍再刷。
   用 ping 而不是 health：health 要探桥接，桥接没起时固定卡 2 秒，4 秒一拍太重。
   服务没起来时静默跳过，交给离线横幅和它自己的自动重连，不在这儿重复报错。 */
let bootIdSeen = null;
function noteBootId(h) {
  if (h && h.boot_id) bootIdSeen = h.boot_id;
}
async function watchBoot() {
  if (location.protocol === 'file:') return;
  try {
    const h = await api('/api/ui/ping');
    if (bootIdSeen && h.boot_id && h.boot_id !== bootIdSeen) {
      if (S.streaming || S.reporting) return;   // 让这轮答完，下一拍再刷
      location.reload();
      return;
    }
    noteBootId(h);
  } catch (e) { /* 服务未起/就绪中：不打扰，离线横幅与自动重连管这块 */ }
}

/* 返回 true 表示已连上。first=true 用于启动首测，重连时不重复改写档案 */
async function connect(first) {
  // file:// 打开时 fetch 必然失败，这不是服务没起，要先把原因说清
  if (location.protocol === 'file:') {
    S.online = false;
    setBadgeOff();
    showOffline('file');
    return false;
  }
  try {
    const h = await api('/api/health');
    applyHealth(h);
    noteBootId(h);
    hideOffline();
    if (h && h.auth && !h.local && !S.token) {
      // 账号模式未登录（lan-share 02）：弹登录页，档案同步等登录后再做。
      // 本机回环免登录（2026-11-27）：127.0.0.1 打开不弹登录页，直接进；
      // 档案走下方单人口径（本机带旧令牌时仍是账号口径，互不打扰）
      showLogin();
      return true;
    }
    try {
      const sp = await api('/api/profile');
      if (h && h.auth && S.token) {
        // 账号模式：档案跟账号走——每人一个服务器槽，互不污染。
        // 服务器有档案 → 首次拉下来（每账号只拉一次，本地改动不被覆盖）；
        // 服务器空而本地有真档案 → 首次绑定上传；换账号/换设备都能续上。
        if (sp && sp.children && sp.children.length) {
          if (load(LS.syncedAcc, '') !== S.phone) {
            S.profile = sp;
            save(LS.profile, S.profile);
            save(LS.syncedAcc, S.phone);
            if (!first) renderProfile();
          }
        } else if (S.profile.children && S.profile.children.some(k => k.name || k.grade || k.province || k.district)) {
          await api('/api/profile', S.profile);
          save(LS.syncedAcc, S.phone);
        }
      } else if (sp && sp.children && sp.children.length && !load(LS.synced, false)) {
        // 本地单人模式：维持原「一次性采纳服务器档案」语义不变
        S.profile = sp;
        save(LS.profile, S.profile);
        save(LS.synced, true);
        if (!first) renderProfile();
      }
    } catch (e) {}
    return true;
  } catch (e) {
    S.online = false;
    setBadgeOff();
    showOffline('down');
    return false;
  }
}

let retryTimer = null;

/* ---------------- 档案完善引导（2026-11-25 需求） ----------------
   新账号登录后必须先弹「完善档案」引导；选了「稍后填」也不能只放过——
   横幅常驻 + 每次提问提醒，直到档案里有了年级为止。 */
function profileReady() {
  return (S.profile.children || []).some(k => k && k.grade);
}

/* 横幅开关：boot / 添加删除孩子 / 档案保存全都走 renderKidChip，这里只认档案本身 */
function updateNudge() {
  const bar = $('#nudgeBar');
  if (!bar) return;
  bar.classList.toggle('hidden', profileReady());
  const go = $('#nudgeBarGo');
  if (go && !go._bound) {
    go._bound = true;
    // 不能只切 tab——用户可能已经停留在档案页，切了也什么都没变。
    // 直接把“基本信息”卡片打开到编辑态，并聚焦到“就读年级”，这样“去完善”才有实质动作。
    go.onclick = () => {
      profSec = 'basic';
      profEdit.basic = true;
      switchTab('profile');
      setTimeout(() => {
        const sel = $('#view-profile select[data-f="grade"]');
        if (sel) sel.focus();
      }, 50);
    };
  }
}

function showProfileNudge() {
  const m = $('#nudgeMask');
  if (!m) return;
  m.classList.remove('hidden');
  const go = $('#nudgeGo'), later = $('#nudgeLater');
  if (go && !go._bound) {
    go._bound = true;
    // 同一个坑：只切 tab 不进编辑态，用户点了没反应。直接打开编辑并聚焦年级。
    go.onclick = () => {
      m.classList.add('hidden');
      profSec = 'basic';
      profEdit.basic = true;
      switchTab('profile');
      setTimeout(() => {
        const sel = $('#view-profile select[data-f="grade"]');
        if (sel) sel.focus();
      }, 50);
    };
  }
  if (later && !later._bound) { later._bound = true; later.onclick = () => { m.classList.add('hidden'); save(LS.nudgeSeen, true); }; }
}

/* ---------------- 轻账号登录（lan-share 02） ---------------- */
function showLogin() {
  const m = $('#loginMask');
  if (!m) return;
  m.classList.remove('hidden');
  // 登录方式由 /api/health 的 auth_mode 决定（2026-12-09 需求 7）：
  //   pin  = 旧口径，要口令；open = 只要手机号+姓名，口令框整块隐藏
  const open = (S.health && S.health.auth_mode === 'open');
  const pinEl = $('#loginPin');
  const tipEl = $('#loginTip');
  if (pinEl) {
    // 注意：项目里 .hidden 是按组件单独定义的（.login-mask.hidden 等），
    // 没有全局 .hidden 类，给 input 加 class 不生效——这里必须直接控制 display。
    pinEl.style.display = open ? 'none' : '';
    pinEl.required = !open;
    if (open) pinEl.value = '';
  }
  if (tipEl) {
    tipEl.textContent = open
      ? '输入手机号和姓名即可登录；第一次登录会自动建号，你的档案会跟着账号走。'
      : '输入手机号和姓名，用同事群里发的口令登录；第一次登录会自动建号，你的档案会跟着账号走。';
  }
  const f = $('#loginForm');
  if (f && !f._bound) {
    f._bound = true;
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = $('#loginBtn');
      const errBox = $('#loginErr');
      if (errBox) errBox.textContent = '';
      btn.disabled = true;
      btn.textContent = '登录中…';
      try {
        const isOpen = (S.health && S.health.auth_mode === 'open');
        const res = await api('/api/auth/login', {
          phone: $('#loginPhone').value.trim(),
          name: $('#loginName').value.trim(),
          pin: isOpen ? '' : $('#loginPin').value.trim(),
        });
        S.token = res.token;
        S.phone = res.phone;
        save(LS.token, res.token);
        save(LS.phone, res.phone);
        // 登录后整页重载最稳：boot 重新走一遍（拉账号档案、重置视图）
        // 刚登录标记只活这一页：重载后 boot 据此弹「完善档案」引导（新账号必弹）
        try { sessionStorage.setItem('qc_just_logged_in', '1'); } catch (e) {}
        location.reload();
      } catch (err) {
        if (errBox) errBox.textContent = err.message || '登录失败';
        toast(err.message || '登录失败');
        btn.disabled = false;
        btn.textContent = '登录';
      }
    });
  }
}

function hideOffline() {
  const box = $('#offlineBox');
  if (box) box.remove();
  if (retryTimer) { clearInterval(retryTimer); retryTimer = null; }
}

function showOffline(reason) {
  const host = $('#chatEmpty');
  if (!host) return;
  let box = $('#offlineBox');
  if (!box) {
    box = document.createElement('div');
    box.className = 'offline';
    box.id = 'offlineBox';
    // 挂在 app 上做浮动横幅：放进滚动区会被后续渲染滚到视野外
    $('.app').appendChild(box);
  }
  if (reason === 'file') {
    box.innerHTML = '<b>这个页面是从文件打开的</b>'
      + '当前地址以 <code>file://</code> 开头，属于本地文件，没有服务可连。<br><br>'
      + '请回到项目文件夹，双击 <code>start_all.bat</code>，'
      + '它会启动服务并自动打开 <code>http://127.0.0.1:8777</code>。';
    return;
  }
  box.innerHTML = '<b>没有连接到本地服务</b>'
    + '服务还没启动，或者刚才被关掉了。双击项目里的 <code>start_all.bat</code> 即可，'
    + '这个页面会<b>自动重连</b>，不用手动刷新。'
    + '<span class="retry-line" id="retryLine">正在重试…</span>';
  startAutoRetry();
}

function startAutoRetry() {
  if (location.protocol === 'file:') return;
  if (retryTimer) clearInterval(retryTimer);
  let n = 0;
  retryTimer = setInterval(async () => {
    n++;
    const ok = await connect(false);
    if (ok) {
      hideOffline();
      renderKidChip();
      renderPresets();
      updatePlaceholder();
      toast('已连接本地服务');
      return;
    }
    const line = $('#retryLine');
    if (line) line.textContent = '正在重试…（第 ' + n + ' 次）';
  }, 4000);
}

/* ---------------- Tab ---------------- */
function switchTab(name) {
  S.tab = name;
  $$('.topnav button').forEach(b => b.classList.toggle('on', b.dataset.tab === name));
  $$('main.view').forEach(v => v.classList.toggle('active', v.id === 'view-' + name));
  $('#composer').style.display = name === 'chat' ? 'flex' : 'none';
  updateDeepRowVisibility();
  updateReportRowVisibility();
  if (name === 'profile') renderProfile();
  if (name === 'report') renderReports();
  if (name === 'career') renderCareer();
  const v = $('#view-' + name);
  if (v) v.scrollTop = 0;
}
$$('.topnav button').forEach(b => b.onclick = () => switchTab(b.dataset.tab));

/* ---------------- 职业卡（《职业分类大典》方向集群） ---------------- */
// ADR-0078：卡片分类标签。小类名（「数学/物理/化学研究人员」）比中类名
// （「科学研究人员」）具体得多，家长一眼能看出这职业研究什么；两者同名时只写一次。
function catTag(c) {
  const xiao = c.xiao_name || '', zhong = c.zhong_name || '';
  if (!xiao && !zhong) return '';
  return ' · ' + esc(xiao || zhong) + (xiao && zhong && xiao !== zhong
    ? '<span style="color:#bbb">（' + esc(zhong) + '）</span>' : '');
}
async function renderCareer(cluster) {
  const box = $('#view-career');
  if (!box) return;
  box.innerHTML = '<div style="padding:28px;color:#888">职业卡加载中…</div>';
  let d;
  try {
    d = await api('/api/career/cards' + (cluster ? '?cluster=' + encodeURIComponent(cluster) : ''));
  } catch (e) {
    box.innerHTML = '<div style="padding:28px">职业字典没加载出来：' + esc(e.message || String(e)) + '</div>';
    return;
  }
  const cards = d.cards || [];
  const chips = (d.clusters || []).map(c =>
    '<button data-cl="' + esc(c.id) + '" style="margin:0 6px 6px 0;padding:6px 12px;border:1px solid #ddd;'
    + 'border-radius:14px;background:' + (c.id === d.cluster ? '#fdeef0' : '#fff') + ';cursor:pointer;font-size:14px">'
    + esc(c.name) + '</button>').join('');
  // 当前方向的学科门类口径（ADR 集群注记）：只在选中某个方向时显示，默认全览不占版面
  const cur = (d.clusters || []).find(c => c.id === d.cluster) || null;
  const noteHtml = (cur && cur.note)
    ? '<div style="font-size:13px;line-height:1.7;color:#555;background:#fafafa;border:1px solid #eee;'
      + 'border-radius:8px;padding:10px 12px;margin-bottom:12px">'
      + (cur.intro ? '<div style="margin-bottom:4px">' + esc(cur.intro) + '</div>' : '')
      + '<div style="color:#777">' + esc(cur.note) + '</div></div>'
    : '';
  const grid = cards.map(c =>
    '<div style="border:1px solid #eee;border-radius:10px;padding:12px">'
    + '<div style="font-weight:600">' + esc(c.name)
    + (c.mark ? ' <span style="font-size:12px;color:#0a7;font-weight:400">' + esc(c.mark) + '</span>' : '') + '</div>'
    + '<div style="font-size:13px;color:#999;margin:2px 0 6px">' + esc(c.code || '') + catTag(c) + '</div>'
    + '<div style="font-size:14px;line-height:1.6">' + esc(c.one_line || '') + '</div>'
    + ((c.majors && c.majors.length) ? '<div style="font-size:13px;margin-top:6px;color:#555">对口专业类：'
        + esc(c.majors.join('、')) + (c.selection ? '（' + esc(c.selection) + '）' : '') + '</div>' : '')
    + '<button data-ask="' + esc(c.name) + '" style="margin-top:9px;padding:4px 10px;border:1px solid #ddd;'
    + 'border-radius:12px;background:#fff;cursor:pointer;font-size:13px">问这个职业</button>'
    + '</div>').join('');
  box.innerHTML = '<div style="padding:20px 24px;max-width:1000px;margin:0 auto">'
    + '<h3 style="margin:0 0 4px">职业探索</h3>'
    + '<div style="font-size:13px;color:#888;margin-bottom:12px">数据来自《中华人民共和国职业分类大典（2022 年版）》共 1636 个职业；这里按方向聚成 ' + (d.clusters || []).length + ' 组，只列面向升学的主推与常见职业。方向归属与「专业门类」对应关系见每个方向下方的说明。</div>'
    + '<div style="margin-bottom:14px">' + chips + '</div>'
    + noteHtml
    + '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:10px">' + grid + '</div></div>';
  box.querySelectorAll('[data-cl]').forEach(b => b.onclick = () => renderCareer(b.dataset.cl));
  box.querySelectorAll('[data-ask]').forEach(b => b.onclick = () => {
    switchTab('chat');
    const inp = $('#composer textarea') || $('#composer input');
    if (inp) { inp.value = b.dataset.ask + '是干什么的？'; inp.focus(); }
  });
}

/* ---------------- 会话（多对话） ---------------- */
function initConvs() {
  const saved = load(LS.convs, null);
  if (saved && Array.isArray(saved.list) && saved.list.length) {
    S.convs = saved.list;
    S.activeConvId = (saved.activeId && S.convs.some(c => c.id === saved.activeId))
      ? saved.activeId : S.convs[0].id;
  } else {
    // 兼容旧版单会话数据
    const legacy = load(LS.sessions, null);
    const msgs = (legacy && legacy.msgs) || [];
    const c = { id: uid(), title: convTitle(msgs), msgs: msgs, updatedAt: Date.now(), entryId: null };
    S.convs = [c];
    S.activeConvId = c.id;
    save(LS.convs, { activeId: c.id, list: S.convs });
  }
  // 旧会话没有 entryId → 归一成通用入口（null），渲染处不用到处判 undefined
  (S.convs || []).forEach(c => { if (c.entryId === undefined) c.entryId = null; });
  S.msgs = curConv().msgs;
}

function curConv() {
  return S.convs.find(c => c.id === S.activeConvId) || S.convs[0];
}

function convTitle(msgs) {
  const first = (msgs || []).find(m => m.role === 'user');
  return first ? first.text.slice(0, 22) : '新对话';
}

function saveConv() {
  const c = curConv();
  if (!c) return;
  c.updatedAt = Date.now();
  if (!c.msgs.length) c.title = '新对话';
  else if (!c.title || c.title === '新对话') c.title = convTitle(c.msgs);
  save(LS.convs, { activeId: S.activeConvId, list: S.convs });
}

function newConv(entryId) {
  if (S.streaming) { toast('当前回答还在生成，稍等一下'); return; }
  // entryId 可选（ADR-0085）：从入口卡片进入时带入；无参/事件对象传入 = 通用入口
  const eid = (typeof entryId === 'string' && entryId) ? entryId : null;
  const c = { id: uid(), title: '新对话', msgs: [], updatedAt: Date.now(), entryId: eid };
  S.convs.unshift(c);
  S.activeConvId = c.id;
  S.msgs = c.msgs;
  saveConv();
  $('#convPanel').classList.add('hidden');
  renderMsgs();
  switchTab('chat');
  renderEntryUI();
  renderPresets();
  updatePlaceholder();
  setTimeout(() => $('#input').focus(), 60);
}

function switchConv(id) {
  $('#convPanel').classList.add('hidden');
  if (id === S.activeConvId) return;
  if (S.streaming) { toast('当前回答还在生成，稍等一下'); return; }
  S.activeConvId = id;
  S.msgs = curConv().msgs;
  saveConv();
  renderMsgs();
  renderEntryUI();
  renderPresets();
  updatePlaceholder();
  updateReportRowVisibility();
}

function renderConvList() {
  const box = $('#convList');
  if (!box) return;
  const list = S.convs.slice().sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  if (!list.length) {
    box.innerHTML = '<div class="conv-empty">还没有对话</div>';
    return;
  }
  box.innerHTML = list.map(c => {
    const n = (c.msgs || []).filter(m => m.role === 'user').length;
    const d = new Date(c.updatedAt || Date.now());
    const time = d.toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
    const ent = c.entryId ? entryById(c.entryId) : null;
    const entTag = ent ? ent.name + ' · ' : '通用 · ';
    // 行本身是 div：里面要放两个按钮，嵌套 button 在 HTML 里是非法的
    return '<div class="conv-item' + (c.id === S.activeConvId ? ' on' : '') + '" data-id="' + c.id + '">'
      + '<button class="conv-open" data-id="' + c.id + '">'
      + '<b>' + esc(c.title || '新对话') + '</b><small>' + esc(entTag) + n + ' 轮 · ' + esc(time) + '</small></button>'
      + '<button class="conv-del" data-id="' + c.id + '" title="删除这条对话" aria-label="删除这条对话">'
      + '<svg viewBox="0 0 12 12" width="11" height="11" fill="none" stroke="currentColor" '
      + 'stroke-width="1.5" stroke-linecap="round"><path d="M2.6 2.6l6.8 6.8M9.4 2.6l-6.8 6.8"/></svg>'
      + '</button></div>';
  }).join('');
  $$('.conv-open', box).forEach(b => b.onclick = (e) => { e.stopPropagation(); switchConv(b.dataset.id); });
  $$('.conv-del', box).forEach(b => b.onclick = (e) => { e.stopPropagation(); delConv(b.dataset.id); });
}

/* 删除一条对话：连同它的消息一起从 localStorage 里抹掉，报告是独立存档、不受影响 */
function delConv(id) {
  if (S.streaming) { toast('当前回答还在生成，稍等一下'); return; }
  const c = S.convs.find(x => x.id === id);
  if (!c) return;
  const n = (c.msgs || []).filter(m => m.role === 'user').length;
  if (!confirm('删除「' + (c.title || '新对话') + '」？\n共 ' + n + ' 轮对话，删除后无法恢复。')) return;

  S.convs = S.convs.filter(x => x.id !== id);
  if (!S.convs.length) {
    // 全部删完就留一个空对话，否则界面上没有可写的地方
    const nc = { id: uid(), title: '新对话', msgs: [], updatedAt: Date.now(), entryId: null };
    S.convs = [nc];
    S.activeConvId = nc.id;
  } else if (S.activeConvId === id) {
    S.activeConvId = S.convs.slice().sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))[0].id;
  }
  S.msgs = curConv().msgs;
  save(LS.convs, { activeId: S.activeConvId, list: S.convs });
  renderConvList();
  renderMsgs();
  toast('已删除');
}

$('#convBtn').onclick = (e) => {
  e.stopPropagation();
  const p = $('#convPanel');
  if (p.classList.contains('hidden')) { renderConvList(); p.classList.remove('hidden'); }
  else p.classList.add('hidden');
};
$('#newConvBtn').onclick = newConv;
$('#convNew').onclick = newConv;
{ const _es = $('#entrySwitch'); if (_es) _es.onclick = switchEntry; }
{ const _esm = $('#entrySheetMask'); if (_esm) _esm.onclick = (e) => { if (e.target && e.target.id === 'entrySheetMask') closeEntrySheet(); }; }
document.addEventListener('click', (e) => {
  const p = $('#convPanel');
  if (!p || p.classList.contains('hidden')) return;
  if (!p.contains(e.target) && !e.target.closest('#convBtn')) p.classList.add('hidden');
});

/* ---------------- 智能体入口（ADR-0085） ---------------- */
function applyEntryCopy() {
  const ui = S.entryUi || {};
  const t = $('#heroTitle'), s = $('#heroSub');
  if (t && ui.hero_title) t.textContent = ui.hero_title;
  if (s && ui.hero_sub) s.textContent = ui.hero_sub;
  const o = $('#entryOr');
  if (o && ui.or_text) o.textContent = ui.or_text;
}

function entryById(id) {
  return (S.entries || []).find(e => e && e.id === id) || null;
}

/* 入口排序（ADR-0085 增节）：featured 靠前、其余按配置顺序；卡片区横向滑动展示全部 */
function orderedEntries() {
  const list = (S.entries || []).filter(Boolean);
  return list.filter(e => e.featured !== false).concat(list.filter(e => e.featured === false));
}

function curEntry() {
  const c = curConv();
  return (c && c.entryId) ? entryById(c.entryId) : null;
}

/* 入口卡片横向滑动（2026-12-18）：桌面鼠标没有触控板时，overflow-x 容器因
   滚动条被隐藏而拖不动，第三张卡点不开。用 Pointer 事件实现按住拖动；
   触屏保持浏览器原生滑动（pointerType=touch 不接管）。拖动后的抬起不算点击。 */
function bindEntrySwipe(el) {
  if (!el || el._swipeBound) return;
  el._swipeBound = true;
  let down = false, startX = 0, startLeft = 0, moved = false;
  el.addEventListener('pointerdown', e => {
    if (e.pointerType !== 'mouse' || e.button !== 0) return;
    down = true; moved = false; startX = e.clientX; startLeft = el.scrollLeft;
    el.classList.add('dragging');
  });
  el.addEventListener('pointermove', e => {
    if (!down) return;
    const dx = e.clientX - startX;
    if (Math.abs(dx) > 4) moved = true;
    el.scrollLeft = startLeft - dx;
  });
  const endDrag = () => {
    if (!down) return;
    down = false;
    el.classList.remove('dragging');
  };
  el.addEventListener('pointerup', endDrag);
  el.addEventListener('pointercancel', endDrag);
  el.addEventListener('pointerleave', endDrag);
  el.addEventListener('click', e => {
    if (moved) { e.preventDefault(); e.stopPropagation(); moved = false; }
  }, true);
}

/* 入口 UI 总开关：通用空态显示入口卡片 + hero；入口态显示上下文条 + 入口开场白。
   所有节点都做空值保护——qc_* 的 DOM 桩环境里这些节点可能不存在。 */
function renderEntryUI() {
  try {
    applyEntryCopy();
    const ent = curEntry();
    const cards = $('#entryCards');
    const allBtn = $('#entryAll');
    const bar = $('#entryBar');
    const barName = $('#entryBarName');
    const intro = $('#entryIntro');
    const entTitle = $('#entryTitle');
    const entOpen = $('#entryOpening');
    const or = $('#entryOr');
    const hero = $('#chatEmpty .hero');
    const greet = $('#chatEmpty .greet');
    const hasHistory = (S.convs || []).some(x => x.msgs && x.msgs.length);
    if (cards) {
      const list = orderedEntries();
      cards.innerHTML = list.map(e =>
        '<button class="entry-card" data-entry="' + esc(e.id) + '">'
        + '<b>' + esc(e.name || '') + '</b>'
        + '<span>' + esc(e.desc || '') + '</span>'
        + '<i>进入 →</i></button>').join('');
      cards.style.display = (ent || !list.length) ? 'none' : 'flex';
      cards.classList.toggle('multi', list.length > 2);
      $$('.entry-card', cards).forEach(b => b.onclick = () => enterEntry(b.dataset.entry));
      bindEntrySwipe(cards);
    }
    if (allBtn) {
      const total = (S.entries || []).length;
      const ui = S.entryUi || {};
      const threshold = Math.max(1, Number(ui.all_threshold) || 8);
      const needAll = total > threshold;
      allBtn.textContent = (ui.all_label || '全部专家') + '（' + total + '）▾';
      allBtn.style.display = (ent || !needAll) ? 'none' : 'flex';
      allBtn.onclick = openEntrySheet;
    }
    if (or) or.style.display = ent ? 'none' : 'flex';
    if (bar) {
      bar.style.display = ent ? 'flex' : 'none';
      if (barName && ent) barName.textContent = ent.name || '';
    }
    if (intro) {
      intro.style.display = ent ? 'block' : 'none';
      if (ent) {
        if (entTitle) entTitle.textContent = ent.name || '';
        if (entOpen) entOpen.textContent = ent.opening || '';
      }
    }
    if (hero) hero.style.display = ent ? 'none' : (hasHistory ? 'none' : 'block');
    if (greet) greet.style.display = ent ? 'none' : 'flex';
  } catch (e) { /* DOM 桩环境缺节点不影响主流程 */ }
}

/* ---------------- 全部专家弹层（分组 + 搜索） ---------------- */
let entryQuery = '';

function openEntrySheet() {
  if (!(S.entries || []).length) return;
  entryQuery = '';
  renderEntrySheet();
  const m = $('#entrySheetMask');
  if (m) m.classList.remove('hidden');
}

function closeEntrySheet() {
  const m = $('#entrySheetMask');
  if (m) m.classList.add('hidden');
}

function renderEntrySheetList() {
  const box = $('#entrySheetList');
  if (!box) return;
  const q = String(entryQuery || '').trim().toLowerCase();
  const list = (S.entries || []).filter(e => {
    if (!q) return true;
    return [e.name, e.desc, e.group].join(' ').toLowerCase().indexOf(q) >= 0;
  });
  if (!list.length) {
    box.innerHTML = '<div class="es-empty">没有匹配的专家</div>';
    return;
  }
  const groups = [], map = {};
  list.forEach(e => {
    const g = e.group || '其他';
    if (!map[g]) { map[g] = []; groups.push(g); }
    map[g].push(e);
  });
  box.innerHTML = groups.map(g =>
    '<div class="entry-group"><h5>' + esc(g) + '</h5>'
    + map[g].map(e => '<button type="button" class="entry-opt" data-entry="' + esc(e.id) + '">'
      + '<b>' + esc(e.name || '') + '</b>'
      + (e.desc ? '<small>' + esc(e.desc) + '</small>' : '')
      + '</button>').join('')
    + '</div>').join('');
  $$('.entry-opt', box).forEach(b => b.onclick = () => {
    const aid = b.dataset.entry;
    closeEntrySheet();
    enterEntry(aid);
  });
}

function renderEntrySheet() {
  const box = $('#entrySheet');
  if (!box) return;
  const ui = S.entryUi || {};
  box.innerHTML = '<div class="es-head"><h4>' + esc(ui.sheet_title || '选择专家入口') + '</h4>'
    + '<button type="button" class="es-close" id="entrySheetClose" aria-label="关闭">✕</button></div>'
    + '<input id="entrySheetSearch" type="search" placeholder="'
    + esc(ui.search_placeholder || '搜索专家或领域…') + '" value="' + esc(entryQuery) + '">'
    + '<div id="entrySheetList"></div>';
  const inp = $('#entrySheetSearch');
  if (inp) inp.oninput = () => { entryQuery = inp.value || ''; renderEntrySheetList(); };
  const cl = $('#entrySheetClose');
  if (cl) cl.onclick = closeEntrySheet;
  renderEntrySheetList();
}

function enterEntry(id) {
  if (!entryById(id)) return;
  closeEntrySheet();
  if (S.streaming) { toast('当前回答还在生成，稍等一下'); return; }
  if (S.reporting) { toast('报告正在生成中，稍等一下'); return; }
  const c = curConv();
  if (c && (!c.msgs || !c.msgs.length)) {
    c.entryId = id;
    saveConv();
  } else {
    newConv(id);
  }
  switchTab('chat');
  renderEntryUI();
  renderPresets();
  updatePlaceholder();
}

/* 入口内他领域引导卡（ADR-0085 ① 方案 B）：去目标入口重问 / 仍在这里问 */
function goEntrySwitch(m) {
  const es = m && m.entrySwitch;
  if (!es || !entryById(es.to)) return;
  if (S.streaming || S.reporting) { toast('当前任务进行中，稍等一下'); return; }
  const q = es.question || m.question || '';
  const conv = curConv();
  const msgs = S.msgs || [];
  const idx = msgs.indexOf(m);
  // 移除本轮（用户提问 + 引导卡），避免新旧会话重复出现同一问
  if (idx > 0 && msgs[idx - 1] && msgs[idx - 1].role === 'user') msgs.splice(idx - 1, 2);
  else if (idx >= 0) msgs.splice(idx, 1);
  if (conv && (!conv.msgs || !conv.msgs.length)) {
    // 当前会话原本为空：原地切入口后重问
    conv.entryId = es.to;
    saveConv();
    renderMsgs();
    renderEntryUI();
    renderPresets();
    updatePlaceholder();
  } else {
    saveConv();          // 旧会话保留原有历史与入口归属
    newConv(es.to);      // 新会话锁定目标入口
  }
  switchTab('chat');
  if (q) send(q);
}

function forceEntryAnswer(m) {
  if (S.streaming || S.reporting) { toast('当前回答还在生成，稍等一下'); return; }
  const q = (m.entrySwitch && m.entrySwitch.question) || m.question || '';
  m.entryForce = true;
  m.entrySwitch = null;
  m.safety = null;
  m.text = '';
  m.done = false; m.failed = false; m.errorMsg = '';
  m.trace = [];
  runTurn(m, q, {}, false, false, null, true);
}

function switchEntry() {
  if (S.streaming) { toast('当前回答还在生成，稍等一下'); return; }
  if (S.reporting) { toast('报告正在生成中，稍等一下'); return; }
  const c = curConv();
  if (c && (!c.msgs || !c.msgs.length)) {
    c.entryId = null;
    saveConv();
    renderMsgs();
  } else {
    newConv();   // 回到通用空态（卡片），旧会话留在对话记录
  }
  switchTab('chat');
  renderEntryUI();
  renderPresets();
  updatePlaceholder();
  setTimeout(() => { const i = $('#input'); if (i && i.focus) i.focus(); }, 60);
}

/* ---------------- 空态 ---------------- */
function renderPresets() {
  const box = $('#presets');
  if (!box) return;
  let list;
  const ent = curEntry();
  if (ent && Array.isArray(ent.examples) && ent.examples.length) {
    // 入口态：只给该入口的示例问题（config app.entries 热改）
    list = ent.examples.map(q => ({ q: String(q), tip: '' }));
  } else {
    // 按档案里的年级挑一组；没档案或年级空着 → 通用组
    const c = activeChild();
    list = PRESET_GROUPS[presetBand(c && c.grade)] || PRESET_GROUPS.general;
  }
  box.innerHTML = list.map((p, i) =>
    '<button class="preset" data-i="' + i + '">' + esc(p.q)
    + (p.tip ? '<span>' + esc(p.tip) + '</span>' : '') + '</button>'
  ).join('');
  $$('.preset', box).forEach(b => b.onclick = () => {
    const p = list[+b.dataset.i];
    $('#input').value = p.q;
    send(p.q);
  });
}

function updatePlaceholder() {
  const c = activeChild();
  const name = c && c.name ? c.name : '孩子';
  const grade = c && c.grade ? c.grade : '';
  // 档案空着就别承诺「结合档案答」——承诺了做不到，比不承诺更糟。
  // blank 必须声明在 if/else 之外：塞进 else 块会让下面的 t += blank 抛
  // ReferenceError，boot 当场崩断，预设/消息/档案页/引导弹窗全部不渲染（2026-11-25 实测教训）。
  const blank = !grade && !(c && (c.district || c.province || c.city));
  // 问诊进行中（ADR-0022）：提示语切到「回答顾问的追问」
  const cvq = curConv();
  const ent = curEntry();
  if (cvq && cvq.consult && !cvq.consult.closed) {
    $('#input').placeholder = '问诊进行中，直接回答顾问刚才的问题…';
  } else if (ent) {
    $('#input').placeholder = '在「' + (ent.name || '') + '」入口提问，会结合档案来答…';
  } else {
    $('#input').placeholder = blank
      ? '直接说问题，我就题作答…'
      : '回答将结合' + name + '的档案数据…';
  }
  const hint = $('#emptyHint');
  if (hint) {
    let t = '你好，欢迎来到咨询室。';
    if (grade) t += name + '现在' + grade + '，' + gradePhrase(grade) + '。';
    t += blank
      ? '档案还没填，现在就可以直接问；想答得更贴合，可以去「档案」补上年级和区县。'
      : '有具体的事直接说，我会结合档案和资料来答。';
    hint.textContent = t;
    const demo = $('#demoHint');
    if (demo) demo.classList.toggle('hidden', !(c && c.demo));
  }
}

function renderKidChip() {
  updatePlaceholder();
  renderPresets();
  // 档案完善引导：添加/删除/保存孩子档案都会重渲染孩子栏，横幅跟着档案实际状态走
  updateNudge();
}

/* ---------------- Markdown ---------------- */
/* 角标 → 官方原文超链接：证据 [n] 的主源链接（第一条）；没有链接的角标不展示。 */
function refLinks(m) {
  const map = {};
  ((m && m.evidence) || []).forEach(e => {
    const url = e.links && e.links.length ? e.links[0].url : '';
    if (url) map[e.id] = url;
  });
  return map;
}

// 角标重排（2026-12-08）：后端角标是**证据 id**，检索挑证后还会剔掉他省资料，
// 编号留空洞，家长看到 [14][3][11] 会以为漏了资料。这里按正文首次出现顺序
// 重排成 1..k；没有官方链接的角标本来就不上屏，不占号。
// 映射只依赖「首次出现」，流式反复渲染同一段文本时，先出现的号永远是 1，
// 后出现的依次递增，不会来回跳。
function citeMapOf(src, refs) {
  const map = {};
  const re = /\[(\d+)\]/g;
  const text = String(src || '');
  let n = 0;
  let m;
  while ((m = re.exec(text))) {
    const id = m[1];
    if (refs && refs[id] && !map[id]) map[id] = ++n;
  }
  return map;
}

function renumberText(src, refs) {
  const map = citeMapOf(src, refs);
  return String(src || '').replace(/[ \t]?\[(\d+)\][ \t]?/g, (_m0, id) => {
    if (!refs || !refs[id]) return '';
    return '[' + (map[id] || id) + ']';
  });
}

function inline(s, refs, citeMap) {
  let t = esc(s);
  // 末尾「政策原文」清单是 markdown 链接，先转，别被角标规则吃掉
  t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, (_m0, label, url) =>
    '<a class="lnk" href="' + url + '" target="_blank" rel="noopener">' + label + '</a>');
  t = t.replace(/[ \t]?\[(\d+)\][ \t]?/g, (_m0, n) => {
    // 产品决策（2026-12-01）：没有官方链接的角标不再展示给家长——角标直接消失，
    // 不留裸数字；后端日志仍完整记录证据，不受此处前端渲染影响。
    // 正则两侧顺带吞掉紧邻的空格：删掉 [n] 后别在「。」「，」前留下一个空格。
    const url = refs && refs[n];
    if (!url) return '';
    const shown = (citeMap && citeMap[n]) || n;
    return '<a class="ref" href="' + esc(url) + '" target="_blank" rel="noopener" title="点开官方原文">[' + shown + ']</a>';
  });
  // 强调只留语义不留符号：粗斜体 → 粗体 → 斜体，从长到短依次吃掉
  t = t.replace(/\*\*\*([^*]+)\*\*\*/g, '<strong><em>$1</em></strong>');
  t = t.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  t = t.replace(/\*([^*]+)\*/g, '<em>$1</em>');
  t = t.replace(/`([^`]+)`/g, '<code>$1</code>');
  // 模型漏配对、或流式渲染赶到半截时，残留的裸 markdown 符号一律不上屏
  t = t.replace(/[*`~]+/g, '');
  return t;
}

/* 答案末尾脚注拆分：`---` 之后、<180 字且像免责声明的纯文本尾段单独显示。
   2026-12-11 实测：政策原文区块（只有 1 条链接时整块 <180 字）也被这条规则
   当成脚注——脚注走 esc() 纯文本渲染，结果 `**政策原文…**` 和 markdown 链接
   原样上屏、不可点。含「政策原文」标题或 markdown 链接的尾段不是脚注，
   留在正文交给 md2html 渲染。 */
function splitFootNote(text) {
  const bodyText = text || '';
  if (!bodyText) return { body: bodyText, foot: '' };
  const parts = bodyText.split(/\n\s*---+\s*\n/);
  const tail = parts.length > 1 ? parts[parts.length - 1].trim() : '';
  const isPolicyBlock = /政策原文/.test(tail) || /\]\(https?:/.test(tail);
  if (tail && tail.length < 180 && !isPolicyBlock && /免责|为准|参考|建议/.test(tail)) {
    return { body: parts.slice(0, -1).join('\n'), foot: tail };
  }
  return { body: bodyText, foot: '' };
}

function md2html(src, refs, streaming) {
  if (!src) return '';
  let text = String(src).replace(/\r/g, '');
  // 流式时收尾经常只有半截标记（**加 到这里断了），先把悬空的尾巴剪掉再渲染，
  // 否则用户全程看着星星在文字前后闪
  if (streaming) text = text.replace(/[*`~]{1,3}\s*$/, '');
  const citeMap = citeMapOf(text, refs);
  const lines = text.split('\n');
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^\s*$/.test(line)) { i++; continue; }
    if (/^\s*---+\s*$/.test(line)) { out.push('<hr>'); i++; continue; }
    // 标题按 Markdown 级别落标签（2026-12-01 字号统一）：以前不管几级都出 <h3>，报告里
    // 九板块标题全成小号次级标题、.doc h2 成了死规则。现在 # / ## → h2（板块），### 及更深 → h3（小节）。
    const h = line.match(/^\s*(#{1,6})\s+(.*)$/);
    if (h) { const lv = h[1].length <= 2 ? 'h2' : 'h3'; out.push('<' + lv + '>' + inline(h[2], refs, citeMap) + '</' + lv + '>'); i++; continue; }
    // 表格
    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|?\s*$/.test(lines[i + 1])) {
      const rows = [];
      const header = line.replace(/^\s*\|/, '').replace(/\|\s*$/, '').split('|').map(s => s.trim());
      i += 2;
      while (i < lines.length && /^\s*\|/.test(lines[i])) {
        rows.push(lines[i].replace(/^\s*\|/, '').replace(/\|\s*$/, '').split('|').map(s => s.trim()));
        i++;
      }
      out.push('<table><thead><tr>' + header.map(c => '<th>' + inline(c, refs, citeMap) + '</th>').join('') + '</tr></thead><tbody>' +
        rows.map(r => '<tr>' + r.map(c => '<td>' + inline(c, refs, citeMap) + '</td>').join('') + '</tr>').join('') + '</tbody></table>');
      continue;
    }
    // 列表
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push('<li>' + inline(lines[i].replace(/^\s*[-*]\s+/, ''), refs, citeMap) + '</li>');
        i++;
      }
      out.push('<ul>' + items.join('') + '</ul>');
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push('<li>' + inline(lines[i].replace(/^\s*\d+\.\s+/, ''), refs, citeMap) + '</li>');
        i++;
      }
      out.push('<ol>' + items.join('') + '</ol>');
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      out.push('<blockquote>' + inline(line.replace(/^\s*>\s?/, ''), refs, citeMap) + '</blockquote>');
      i++; continue;
    }
    const buf = [line];
    i++;
    while (i < lines.length && !/^\s*$/.test(lines[i]) && !/^\s*(#{1,6}\s|\||[-*]\s|\d+\.\s|>|---)/.test(lines[i])) {
      buf.push(lines[i]); i++;
    }
    out.push('<p>' + inline(buf.join(' '), refs, citeMap) + '</p>');
  }
  return out.join('');
}

/* 「下一步可以问」章转成可点击的问题 chips（ADR-0014）。
   语义是「家长接着问我们」：点一下即作为新问题发送，同一会话里答得更具体。
   只收句尾带问号的行，其余内容原样保留；流式期间不转，生成完成重渲染时再转。 */
function nextQChips(html) {
  // 标题级别放开到 h2/h3（2026-12-01）：md2html 现在按 #/## 出 h2、### 出 h3，
  // 这一章有可能是任一级，不能只认 <h3>，否则「下一步可以问」不再转成可点的 chips。
  const m = html.match(/<(h2|h3)>([^<]*下一步可以问[^<]*)<\/\1>([\s\S]*?)(?=<h2>|<h3>|$)/i);
  if (!m) return html;
  // 线上真实形态（2026-12-01 实测）：这一章下面直接是「……？」纯文本，没有列表符号；md2html
  // 还会把相邻两行并进同一个 <p>。旧写法只认 <li>/<p> 且整段判一次，一句都转不出来。
  // 现在按块、按行、按问号切到句子级，含问号的抽成 chips，其余留原处。
  const qs = [];
  // 分块拼接：把这一章拆成「块 → 行 → 句」，含问号的句子抽出来做 chips，其余按原顺序拼回去，
  // 不能把块拆开后丢在原处的非问句（曾把「政策原文」清单整个漏掉）。
  const blocks = [];
  m[3].replace(/<(li|p)>([\s\S]*?)<\/\1>/g, (_, tag, inner) => { blocks.push({ tag, inner }); return ''; })
    .split('\n').forEach(line => {
      const t = line.trim();
      if (t) blocks.push({ tag: 'p', inner: t });
    });
  let listOpen = false;
  // 问句可能被成对引号包着（「…？」）——引号是标点不是 chip 内容。
  // 旧实现按 /(?<=[？?])\s*/ 切，问号后的收尾引号「」会留在原地变成孤零零的 <p>」</p>；
  // 多问连写时还会切出「」「问题二…？这种带脏字符的 chip（2026-12-07 实测）。
  // 现在：按问号切 → 问句去掉首尾引号；只剩收尾引号的碎片直接丢弃，不进正文。
  const ONLY_CLOSERS = /^[」』”"’）)\]]+$/;
  const out = blocks.map(b => {
    const parts = [];
    (b.inner || '').split('\n').forEach(raw => {
      let prevWasQ = false;
      raw.split(/(?<=[？?])/).forEach(piece => {
        let t = piece.trim();
        if (!t) return;
        // 紧跟问句的收尾引号：连同其后紧挨着的收尾符号一起去掉
        if (prevWasQ) t = t.replace(/^[」』”"’]+/, '').trim();
        prevWasQ = false;
        if (!t) return;
        if (/[？?]$/.test(t)) {
          // 问句：剥掉外层开引号（含多问连写残留的」「）
          const q = t.replace(/^[「『“"」]+/, '').trim();
          if (q) qs.push(q);
          prevWasQ = true;
        } else if (!ONLY_CLOSERS.test(t)) {
          parts.push(t);
        }
      });
    });
    const closeList = () => { const s = listOpen ? '</ul>' : ''; listOpen = false; return s; };
    if (!parts.length) return '';
    if (b.tag === 'li') {
      const open = listOpen ? '' : '<ul>';
      listOpen = true;
      return open + '<li>' + parts.join('') + '</li>';
    }
    return closeList() + '<p>' + parts.join(' ') + '</p>';
  }).join('') + (listOpen ? '</ul>' : '');
  if (!qs.length) return html;
  // 固定 3 个（ADR-0050）：只渲染前 3 个，多写的不给家长看（后验另记 WARNING）。
  // 少于 3 个不补——宁可少一个，也不拿凑数的问题占位置。
  const chips = '<div class="next-qs">' + qs.slice(0, 3).map(q =>
    '<button class="chip next-q" data-q="' + esc(q) + '">' + esc(q) + '</button>').join('') + '</div>';
  // 2026-12-15 位置修正：代码在「下一步可以问」章后面追加的固定提醒/政策原文，
  // 不能压在「下一步可以问」标题下面（标题会孤零零跟着别的内容，chips 却到最底）。
  // 把非问句内容（提醒、政策原文清单）移到标题前，标题+chips 放最后：
  // 正文 → 选科与专业就业提醒 → 政策原文 → 下一步可以问（标题+chips）。
  return html.slice(0, m.index) + out
    + '<' + m[1] + '>' + m[2] + '</' + m[1] + '>' + chips
    + html.slice(m.index + m[0].length);
}

/* 详细规划 chip（ADR-0052）：插进「下一步可以问」chips 容器（排最前，入口醒目）；
   正文没有尾章容器时单独占一行。 */
function deepChipWrap(chip, html) {
  if (!chip) return html;
  const TAG = '<div class="next-qs">';
  const i = html.indexOf(TAG);
  if (i >= 0) return html.slice(0, i + TAG.length) + chip + html.slice(i + TAG.length);
  return html + TAG + chip + '</div>';
}

/* ---------------- 资料溯源面板（2026-12-09） ---------------- */
/* 家长端只读面板：这一题检索回了哪些资料、挑证判定相关与否、正文引用了几段，
   以及本轮作答依据是本地知识库、联网检索还是模型通识。
   数据全部来自 /api/prepare 已下发的 evidence / evidence_pool / coverage，
   不重新检索、不改提示词、不进生成链路。 */
function citedIdsIn(text) {
  const out = {};
  const re = /\[(\d+)\]/g;
  const s = String(text || '');
  let m;
  while ((m = re.exec(s))) out[m[1]] = true;
  return out;
}

function evKey(it) {
  // evidence 是切片（title/file_name 是切片文件名），evidence_pool 是候选段；
  // 两者 chunk_id 常为空，按文件归并才认得出「同一份资料」，也避免同一文档的多个段重复列。
  if (!it) return '';
  const file = String(it.file_name || it.source || '');
  if (file) return 'f:' + file;
  const cid = String(it.chunk_id || '');
  if (cid) return 'c:' + cid;
  return 't:' + String(it.title || '') + '|' + String(it.section_title || '');
}

function evSrcTag(e) {
  if (!e || !e.web) return { cls: 'local', text: '本地库' };
  if (e.tier === 'official') return { cls: 'web-on', text: '联网·官方' };
  if (e.tier === 'unofficial') return { cls: 'web-off', text: '联网·非官方' };
  return { cls: 'web-unk', text: '联网·未标来源' };
}

function evTitleOf(e) {
  return String((e && (e.section_title || e.file_name || e.title)) || '未命名资料').trim();
}

function evRow(e, idx, state) {
  const tag = evSrcTag(e);
  const score = (e && e.score != null && isFinite(e.score)) ? Number(e.score).toFixed(2) : '—';
  const cited = state === 'cited';
  const stateText = cited ? '已引用' : (state === 'picked' ? '入选·未引用' : '未入选（低相关）');
  return '<div class="evp-item' + (cited ? ' cited' : '') + '">'
    + '<span class="evp-id">' + (e && e.id != null ? e.id : (idx + 1)) + '</span>'
    + '<div class="evp-main"><div class="evp-t" title="' + esc(String((e && e.content) || '').slice(0, 160)) + '">'
    + esc(evTitleOf(e)) + '</div>'
    + '<div class="evp-m"><span class="evp-tag ' + tag.cls + '">' + tag.text + '</span>'
    + '<span>匹配分 ' + score + '</span>'
    + '<span class="evp-st' + (cited ? ' ok' : '') + '">' + stateText + '</span></div></div></div>';
}

function evPanel(m) {
  if (!m || m.role !== 'ai' || m.gradeAsk || m.streaming) return '';
  const ev = m.evidence || [];
  const pool = m.pool || [];
  const cov = m.coverage || {};
  const pick = cov.pick || {};
  const web = cov.web || {};
  // server.py 的 coverage.web 形如 {trigger, n, official, unofficial, unknown}；兼容旧的 count 字段
  const webN = (typeof web.n === 'number') ? web.n : (typeof web.count === 'number' ? web.count : 0);
  // 报告/问诊收口等没有检索信息的气泡直接不展示
  if (!ev.length && !pool.length && !webN && !pick.reason) return '';

  const cited = citedIdsIn(m.text);
  const citedEv = ev.filter(e => cited[String(e && e.id)]);
  const localCited = citedEv.filter(e => !e.web).length;
  const webCited = citedEv.filter(e => !!e.web).length;

  // 相关性口径直接取挑证模型的 answerable；没判定就写未判定，不硬编
  const relMap = { full: '可完整作答', partial: '部分相关', no: '不相关（资料撑不起这一问）' };
  const rel = relMap[String(pick.answerable || '')] || (ev.length ? '未判定' : '无本地资料');

  // 作答依据：正文角标落在本地/联网证据上；一段都没引用时区分通识与未标注
  let src, srcCls, srcWhy = '';
  if (localCited) { src = webCited ? '本地知识库 ＋ 联网补充' : '本地知识库'; srcCls = 'local'; }
  else if (webCited) { src = '联网检索'; srcCls = 'web-on'; }
  else if (!ev.length && (cov.status === 'none' || pick.answerable === 'no')) { src = '模型通识'; srcCls = 'general'; srcWhy = '检索资料不能支撑回答'; }
  else if (webN) { src = '联网检索（正文未标注）'; srcCls = 'web-on'; }
  else if (ev.length) { src = pick.answerable === 'no' ? '模型通识（资料不相关）' : '知识库资料（正文未标注）'; srcCls = 'general'; }
  else { src = '模型通识'; srcCls = 'general'; }

  // 联网触发原因（W-01 trace 里带「触发=…」）
  const wTr = (m.trace || []).find(t => t && t.code === 'W-01');
  const wTrig = wTr ? ((String(wTr.text).match(/触发=([^｜|]+)/) || [])[1] || '').trim() : '';

  // 未入选候选：按文件归并去重（同一文档多个段只列一次），按匹配分从高到低，最多 12 份
  const pickedKeys = {};
  ev.forEach(e => { pickedKeys[evKey(e)] = true; });
  const restMap = {};
  pool.forEach(it => { const k = evKey(it); if (!pickedKeys[k] && !restMap[k]) restMap[k] = it; });
  const rest = Object.keys(restMap).map(k => restMap[k])
    .sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0));
  const poolRows = rest.slice(0, 12).map((it, i) => evRow(it, i, 'pool')).join('');
  const more = rest.length > 12 ? '<div class="evp-line">…另有 ' + (rest.length - 12) + ' 份未展开</div>' : '';

  const modeText = ({ model: '模型挑证', rule: '规则排序' })[String(pick.mode || '')] || String(pick.mode || '—');
  const pickLine = (pick.mode || pick.n != null || pick.reason)
    ? '<div class="evp-line"><i>挑证</i>' + esc(modeText) + '／' + (pick.n != null ? pick.n + ' 段' : '—')
      + (pick.reason ? '　' + esc(String(pick.reason)) : '') + '</div>'
    : '';
  const missLine = pick.ans_missing ? '<div class="evp-line"><i>缺口</i>' + esc(String(pick.ans_missing)) + '</div>' : '';
  const trig = String(web.trigger || wTrig || '');
  const webLine = webN
    ? '<div class="evp-line"><i>联网</i>' + webN + ' 条（官方 ' + (web.official || 0) + ' / 非官方 ' + (web.unofficial || 0) + ' / 未知 ' + (web.unknown || 0) + '）'
      + (trig ? '　触发：' + esc(trig) : '') + '</div>'
    : (trig ? '<div class="evp-line"><i>联网</i>触发：' + esc(trig) + '（未取回结果）</div>' : '');

  return '<details class="evp"><summary>'
    + '<b>资料溯源</b>'
    + '<span class="evp-chip ' + srcCls + '">' + esc(src) + '</span>'
    + '<span class="evp-chip">候选 ' + (pool.length + webN || ev.length) + ' 段</span>'
    + '<span class="evp-chip">入选 ' + ev.length + ' 段</span>'
    + (webN ? '<span class="evp-chip web-on">联网 ' + webN + ' 条</span>' : '')
    + '<span class="evp-chip">引用 ' + citedEv.length + ' 段</span>'
    + '</summary><div class="evp-body">'
    + '<div class="evp-line"><i>相关性</i>' + esc(rel) + (srcWhy ? '　→ ' + esc(srcWhy) : '') + '</div>'
    + pickLine + webLine + missLine
    + (ev.length ? '<div class="evp-list">' + ev.map((e, i) => evRow(e, i, cited[String(e.id)] ? 'cited' : 'picked')).join('') + '</div>' : '')
    + (rest.length ? '<details class="evp-more"><summary>未入选候选资料 ' + rest.length + ' 份（挑证未选，相关性较低）</summary><div class="evp-list">' + poolRows + '</div>' + more + '</details>' : '')
    + '</div></details>';
}

/* ---------------- 消息渲染 ---------------- */
function renderMsgs() {
  const box = $('#msgs');
  box.innerHTML = '';
  $('#chatEmpty').style.display = S.msgs.length ? 'none' : 'block';
  const hero = $('#chatEmpty .hero');
  if (hero) {
    const hasHistory = (S.convs || []).some(c => c.msgs && c.msgs.length);
    hero.style.display = hasHistory ? 'none' : 'block';
  }
  renderEntryUI();
  S.msgs.forEach(m => box.appendChild(m.role === 'user' ? userEl(m) : aiEl(m)));
  box.scrollIntoView({ block: 'end' });
  if (S.msgs.length) window.scrollTo(0, document.body.scrollHeight);
}

function userEl(m) {
  const d = document.createElement('div');
  d.className = 'msg-user';
  d.innerHTML = '<div class="bubble">' + esc(m.text) + '</div>';
  return d;
}

function aiEl(m) {
  const d = document.createElement('div');
  d.className = 'msg-ai';
  d.dataset.id = m.id;
  const color = AGENT_COLOR[m.agent ? m.agent.id : 'general'] || '#5e6e7e';
  // 没有专家归属时用平台身份（2026-12-09 改名：原「启程」已停用）
  const initial = m.agent ? m.agent.name.slice(0, 1) : '罗';

  let head = '<div class="ai-head">'
    + '<span class="avatar" style="color:' + color + ';background:' + color + '14">' + esc(initial) + '</span>'
    + '<div class="who"><b>' + esc(m.agent ? m.agent.name : '成长罗盘规划助手') + '</b>'
    + '<small>' + (m.consult && !m.consultClosed
        ? '对话式问诊 · 第 ' + m.consult.round + '/' + m.consult.max_rounds + ' 轮'
        : '本轮回答将结合' + esc(m.childBrief || '孩子') + '的档案数据') + '</small></div></div>';

  let think = '';
  if (m.trace && m.trace.length && !m.awaitingForm) {
    const steps = thinkSteps(m);
    think = '<details class="think"' + (m.thinking ? ' open' : '') + '><summary>'
      + '<span class="dot' + (m.thinking ? ' pulse' : '') + '"></span>'
      + (m.thinking ? '深度思考中' : '已完成深度思考')
      + '</summary><div class="think-steps">'
      + steps.map(st => '<div class="step' + (st.done ? ' done' : (st.active ? ' active' : '')) + '">' + esc(st.label) + '</div>').join('')
      + '</div></details>';
  }

  let gate = '';
  if (m.gate && (m.gate.status === 'blocked' || m.gate.status === 'unknown' || m.gate.status === 'partial')) {
    const cls = m.gate.status === 'blocked' ? 'stop' : 'warn';
    const txt = m.gate.status === 'blocked'
      ? '<b>时效校验未通过</b>　目标 ' + m.gate.target + ' 年，检索资料最新 ' + (m.gate.newest || '—') + ' 年 → 已按 ' + (m.gate.newest || '往') + ' 年口径作答'
      : (m.gate.status === 'unknown'
        ? '<b>时效无法校验</b>：检索到的资料未标注发布年份，结论请以官方文件为准。'
        : '<b>时效提示</b>：目标 ' + m.gate.target + ' 年，资料最新至 ' + (m.gate.newest || '—') + ' 年，可能未覆盖年度调整。');
    gate = '<div class="gate ' + cls + '">' + txt + '</div>';
  }

  // 产品决策（2026-12-01）：聊天回答下方的“依据链”原始资料面板不再展示给家长——
  // 文件名/机关/年份对家长没有意义，容易误读成官方出处；后端日志仍完整记录 m.evidence，不受影响。
  const ev = '';

  // 脚注拆分（2026-12-11 抽成纯函数，qc_next_q_check.js 有断言）
  const _foot = splitFootNote(m.text || '');
  let bodyText = _foot.body;
  let footText = _foot.foot;
  const waiting = m.awaitingForm && !m.done;
  const ack = (m.form && m.form.ack) ? '<p class="wait-note">' + esc(m.form.ack) + '</p>' : '';
  const refs = refLinks(m);
  // 详细规划追问（ADR-0052）：直答完成后追加一条「给出更详细的计划」——服务端
  // 判定（learning+直答+规划词）才给 offer，点击后按原问题联网检教材重排详细版。
  // 放在「下一步可以问」同一行的 chips 容器里，样式零新增；正文没有尾章（如
  // DEEP 问诊流，天然不给 offer）时单独占一行。
  let deepChip = '';
  if (m.done && !m.streaming && m.deepPlanOffer && m.deepPlanText) {
    deepChip = '<button class="chip next-q deep-plan" data-act="deepPlan" data-q="' + esc(m.deepPlanText) + '">' + esc(m.deepPlanText) + '</button>';
  }
  const body = '<div class="md">'
    + (bodyText ? deepChipWrap(deepChip, (m.done && !m.streaming) ? nextQChips(md2html(bodyText, refs)) : md2html(bodyText, refs))
      : waiting
        ? ack + '<p class="wait-note">写回答之前，想先跟您确认几项信息，这样结论会更贴合您家孩子。<br>'
          + '不想填也没关系，直接跳过，我按通用情况来答。</p>'
          + '<button class="act primary wait-btn" data-act="form">补充这几项信息</button>'
        : '<div class="work"><span class="work-dots"><i></i><i></i><i></i></span>'
          + '<span class="work-text">' + (m.agent ? m.agent.name + '正在组织答案…' : '正在认真看您的问题…')
          + '</span></div>')
    + (m.streaming ? '<span class="caret"></span>' : '') + '</div>'
    + (footText ? '<div class="ai-foot">' + esc(footText) + '</div>' : '');

  let actions = '';
  if (m.done) {
    if (m.entrySwitch) {
      // ADR-0085 ①：入口内他领域引导卡——一键切入口 / 仍在这里问
      const es = m.entrySwitch || {};
      actions = '<div class="ai-actions">'
        + '<button class="act primary" data-act="switchEntry">去「' + esc(es.to_name || '') + '」入口</button>'
        + '<button class="act" data-act="entryForce">仍在这里问</button>'
        + '</div>';
    } else if (m.failed) {
      actions = '<div class="ai-actions"><button class="act primary" data-act="retry">重试这次回答</button></div>';
    } else {
      // 报告按钮（ADR-0045）：direct/auto 会话常显（整场会话汇总 + 报告前盘点补问）；
      // 问诊流只在收口那条消息出现（问够了报告信息也够了）；历史消息没有
      // flow 字段时回退看 consult（老会话兼容）
      // 安全闸门固定文案（m.safety）不给报告入口：那不是咨询回答，无从汇总。
      const canReport = entryAllowsReport() && !m.safety
        && (m.flow ? (m.flow !== 'consult' || !!m.consultClosed) : !!m.consult);
      actions = '<div class="ai-actions">'
        + (canReport ? '<button class="act primary" data-act="report">生成规划报告</button>' : '')
        + (m.reportAsk ? '<button class="act primary" data-act="reportSkip">跳过提问，直接生成报告</button>' : '')
        + '<button class="act" data-act="copy">复制回答</button>'
        + (m.form ? '<button class="act" data-act="form">补充信息重答</button>' : '')
        + '</div>';
    }
  }

  // 入口他领域提示（ADR-0085）：回答完成后在正文下方给一句「可到 XX 入口细聊」
  const hint = (m.entryHint && m.done) ? '<div class="msg-hint">' + esc(m.entryHint) + '</div>' : '';
  // 资料溯源（2026-12-09）：回答完成后展开可见；生成中不占位
  const evp = (m.done && !m.streaming) ? evPanel(m) : '';
  d.innerHTML = head + think + gate + body + hint + evp + (m.done && m.kind !== 'MEDICAL' ? '' : '') + ev + actions;
  $$('button[data-act]', d).forEach(b => b.onclick = () => {
    if (b.dataset.act === 'report') makeReport(m);
    if (b.dataset.act === 'reportSkip') skipReportAsks();
    if (b.dataset.act === 'switchEntry') goEntrySwitch(m);
    if (b.dataset.act === 'entryForce') forceEntryAnswer(m);
    if (b.dataset.act === 'copy') { navigator.clipboard.writeText(renumberText(m.text || '', refs)).then(() => toast('已复制')); }
    if (b.dataset.act === 'form' && m.form) openSheet(m);
    if (b.dataset.act === 'retry') { runTurn(m, m.question, m.extra || {}, false, false, null, true); }
  });
  // 「下一步可以问」的问题 chips：点一下即作为新问题发送（同会话上下文会带过去）。
  // 「给出更详细的计划」（ADR-0052）是特殊 chip：按触发它的原问题走详细规划链
  // （服务端 deep_plan 分支：联网检教材 + 原直答机制重排），不把它当普通新问题。
  $$('.next-q', d).forEach(b => b.onclick = () => {
    if (b.classList.contains('deep-plan') && m.question) {
      send(b.dataset.q, { deepPlan: { ref_question: m.question } });
      return;
    }
    send(b.dataset.q);
  });
  return d;
}

function thinkSteps(m) {
  const codes = (m.trace || []).map(t => t.code);
  const ev = (m.trace || []).find(t => t.code === 'E-04');
  const num = ev ? (String(ev.text).match(/命中\s*(\d+)\s*段/) || [])[1] : null;
  const done = codes.includes('S-02') || codes.includes('S-03');
  return [
    { label: '收集孩子信息', done: done },
    { label: num ? '已检索到 ' + num + ' 段相关资料' : '检索相关资料', done: codes.includes('E-04') },
    { label: '生成回答', done: !!m.text && !m.streaming, active: !!m.streaming },
  ];
}

function patchAi(m) {
  renderQueue.delete(m.id);
  const old = $('.msg-ai[data-id="' + m.id + '"]');
  if (!old) { renderMsgs(); return; }
  const fresh = aiEl(m);
  old.replaceWith(fresh);
}

/* ---------------- 发送与流式 ---------------- */
// opts.deepPlan（ADR-0052）：点「给出更详细的计划」进来的轮——原问题挂在
// opts.deepPlan.ref_question 上，服务端据此按原问题路由/判型/联网检教材。
async function send(text, opts) {
  text = (text || '').trim();
  if (!text || S.streaming) return;
  if (!S.online) { toast('未连接本地服务，请先运行 start.bat'); return; }
  const c = activeChild();
  if (!c) { toast('请先在「档案」建立孩子信息'); switchTab('profile'); return; }
  // 档案完善引导（2026-11-25）：选了「稍后填」也每次都提——填上年级区县，回答才能贴合孩子
  if (!profileReady()) toast('档案还没填年级，本次按通用情况回答——填上会更准');

  // 上一条还在等补充信息：用户直接问新的，那条就放弃，不生成，省一次调用
  const pending = S.msgs.find(x => x.role === 'ai' && x.awaitingForm);
  if (pending) {
    pending.awaitingForm = false;
    pending.done = true; pending.streaming = false; pending.thinking = false;
    pending.text = '> 已跳过补充信息，本次未生成回答。';
    patchAi(pending);
    $('#sheetMask').classList.add('hidden');
  }

  // 报告补问的回答（ADR-0045）：不触发一轮新问答——用户消息入会话历史后
  // 直接进报告链（第二轮盘点→封顶直接生成），避免补问回答被当成新问题答一遍
  const convR = curConv();
  if (convR && convR.report && convR.report.pending) {
    $('#input').value = '';
    $('#input').style.height = 'auto';
    S.msgs.push({ id: uid(), role: 'user', text: text });
    renderMsgs();
    await reportAnswer();
    return;
  }

  $('#input').value = '';
  $('#input').style.height = 'auto';
  S.msgs.push({ id: uid(), role: 'user', text: text });
  S.msgs.push({ id: uid(), role: 'ai', agent: null, text: '', trace: [], thinking: true, streaming: true, done: false, question: text, deepPlan: (opts && opts.deepPlan) || null });
  renderMsgs();

  await runTurn(S.msgs[S.msgs.length - 1], text, {});
}

let curCtrl = null;

const ICON_SEND = '<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21.5 2.5 10.5 13.5"/><path d="M21.5 2.5 14.5 21.5l-4-8-8-4 19-7z"/></svg>';
const ICON_STOP = '<svg viewBox="0 0 24 24" width="19" height="19"><rect x="7" y="7" width="10" height="10" rx="2.5" fill="currentColor"/></svg>';

function setBusy(busy) {
  const b = $('#sendBtn');
  if (!b) return;
  b.classList.toggle('stop', busy);
  b.innerHTML = busy ? ICON_STOP : ICON_SEND;
  const inp = $('#input');
  if (busy) inp.placeholder = '正在认真想，马上就好…';
  else updatePlaceholder();
}

// 问诊模式的对话历史（ADR-0022）：只收有正文的消息，跳过被中断/占位/生成失败的；chat 侧与报告共用
/* ADR-0065：取当前消息之前最近几条用户发言（从新到旧），作为追问还原的上文链。
   只取「最近一条」不够——「北京… → 河北呢 → 河南呢」里紧邻的上文正是「河北呢」，
   它本身也是零主题短追问，还原不出主语。服务端会沿这条链往回找第一条带主题的。 */
function prevQuestionChain(m, limit) {
  const arr = S.msgs || [];
  const i = arr.indexOf(m);
  const out = [];
  for (let k = (i < 0 ? arr.length : i) - 1; k >= 0 && out.length < (limit || 5); k--) {
    const c = arr[k];
    if (!c || c.role !== 'user') continue;
    const t = String(c.text || '').trim();
    if (!t || /^> (已跳过|已停止)/.test(t)) continue;
    out.push(t.slice(0, 120));
  }
  return out;
}

function consultMessages() {
  return (S.msgs || [])
    .filter(m => m.text && m.text.trim()
      && !/^> (已跳过|已停止)/.test(m.text.trim())
      && !/没能生成|没能开始/.test(m.text))
    .map(m => ({ role: m.role === 'user' ? 'user' : 'assistant', content: m.text }));
}

async function runTurn(m, question, extra, keepText, skipForm, touched, retry) {
  const turn = (m._turn = (m._turn || 0) + 1);
  // 一问一个 qid：prepare / stream / 报告 都用它，后端据此把日志写进同一个文件
  const qid = m.qid || (m.qid = 'q' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6));
  if (m._ctrl) { try { m._ctrl.abort(); } catch (e) {} }
  const ctrl = new AbortController();
  m._ctrl = ctrl;
  curCtrl = ctrl;
  S.streaming = true;
  setBusy(true);
  if (!keepText) { m.text = ''; }
  m.failed = false; m.errorMsg = '';
  m.streaming = true; m.done = false; m.thinking = true;
  m.trace = m.trace || [];

  // 追问轮次：m.askRound 记录「已经问过几轮」，由上一轮 prepare 返回的 form.round 写入。
  // 作答、跳过、重试都沿用同一个轮次，只有全新提问才归零。
  const hasExtra = !!(extra && Object.keys(extra).length);
  // 问诊模式（ADR-0022）：顾问收口前，后续输入都算同一轮问诊的续答，轮次接着数；
  // 收口后归零。轮次记在会话上（conv.consult）——每条家长消息都是新的消息对象，
  // 消息自己的 askRound 是 0，续接必须读会话里存的轮次，不是消息的。
  const convC = curConv();
  const contConsult = !!(convC && convC.consult && !convC.consult.closed);
  const askRound = contConsult ? (convC.consult.round || 0)
    : (hasExtra || skipForm || retry) ? (m.askRound || 0) : 0;
  if (!contConsult && !hasExtra && !skipForm && !retry) { m.askRound = 0; m._postShown = false; }

  let prep;
  try {
    // 追问沿用上一轮专家：追问是对同一话题的深入，agent 是会话状态，
    // 不该按新句子的表面词根重新猜（后端只在 ask_round>0 时采纳）。
    // 问诊续答（ADR-0022）每条都是新消息、本条的 agent 还没拿到——
    // 要往前找最近一条带 agent 的回复，否则第三轮起路由会漂走。
    let prevAgent = (m.agent && m.agent.id) || '';
    if (!prevAgent && askRound > 0) {
      for (let i = S.msgs.length - 2; i >= 0; i--) {
        const x = S.msgs[i];
        if (x.role === 'ai' && x.agent && x.agent.id) { prevAgent = x.agent.id; break; }
      }
    }
    prep = await api('/api/prepare', {
      qid: qid, question: question, profile: S.profile, flow: deepFlow(),
      extra_slots: extra || {}, session_slots: (curConv() || {}).ctx || {},
      ask_round: askRound, force_answer: !!retry,
      prev_agent: prevAgent,
      // ADR-0085：入口即路由——选了什么入口就锁定该专家（整条会话都传同一个 entry）
      entry: (curConv() && curConv().entryId) || '',
      // 入口内他领域引导卡（ADR-0085 ①）：点「仍在这里问」后带 true，跳过引导按当前入口硬答
      entry_force: !!m.entryForce,
      // ADR-0065：追问还原的上文链（从新到旧）。多级追问时紧邻上文本身零主题，
      // 服务端需沿链往回找第一条带主题的发言。
      prev_questions: prevQuestionChain(m),
      deep_plan: m.deepPlan || null,   // ADR-0052 详细规划轮：带原问题，服务端按它路由/检教材
    }, ctrl.signal);
  } catch (err) {
    if (m._turn !== turn || err.name === 'AbortError') return;
    m.thinking = false; m.streaming = false; m.done = true;
    m.text = '**没能开始这次咨询**：' + err.message;
    patchAi(m); S.streaming = false; setBusy(false);
    return;
  }

  if (m._turn !== turn) return;
  m.agent = prep.agent;
  m.trace = prep.trace || [];
  m.gate = prep.gate || {};
  m.evidence = prep.evidence || [];
  // 资料溯源面板（2026-12-09）：候选池随 prepare 下发，只做展示，不参与生成。
  m.pool = prep.evidence_pool || [];
  m.coverage = prep.coverage || {};
  m.slots = prep.slots || {};
  m.kind = prep.kind || 'GENERAL';
  m.childBrief = prep.child_brief;
  m.form = prep.form;
  // 详细规划追问（ADR-0052）：prepare 判定本轮直答要不要在尾部多出一条「要更详细
  // 的规划吗」。措辞由服务端从配置下发（前后端不双维护）；详细版轮服务端不会再给。
  m.deepPlanOffer = !!prep.deep_plan_offer;
  m.deepPlanText = prep.deep_plan_text || '';
  // 条件类问题：先作答，答完再弹核对表，所以后端的表单走 post_form 这条通道
  m.postForm = prep.post_form || null;
  m.profileMask = prep.profile_mask || [];
  m.answerMode = prep.answer_mode || null;
  m.answerNote = prep.answer_note || '';
  // 通用入口多维度拆分（ADR-0085）：回传 split 给 /api/chat/stream；入口他领域提示
  m.split = (prep.split && Array.isArray(prep.split) && prep.split.length >= 2) ? prep.split : null;
  m.entryHint = prep.entry_hint || '';
  m.entrySwitch = prep.entry_switch || null;
  // 入口内他领域引导卡（ADR-0085 ① 方案 B）：不硬答错库，先问是否切到目标入口
  if (prep.entry_switch) {
    const es = prep.entry_switch || {};
    m.text = es.text || ('这看起来是「' + (es.to_name || '') + '」的问题。要切换到「' + (es.to_name || '') + '」入口回答吗？');
    m.done = true; m.streaming = false; m.thinking = false;
    m.agent = prep.agent || m.agent;
    m.safety = 'entry_switch';   // 不给报告入口
    m.evidence = []; m.pool = []; m.coverage = {};
    patchAi(m);
    S.streaming = false;
    if (curCtrl === ctrl) curCtrl = null;
    setBusy(false);
    persistSession();
    updateReportRowVisibility();
    return;
  }
  // 内容安全闸门（2026-12-11）：命中越界请求时服务端直接给固定文案，
  // 不调 /api/chat/stream（省一次生成，也避免模型改写话术）。
  // 前端按普通完成态渲染：done=true、无依据链、无报告入口。
  if (prep.safety && prep.safety_reply) {
    m.text = prep.safety_reply;
    m.done = true; m.streaming = false; m.thinking = false;
    m.safety = prep.safety.tier;
    m.evidence = []; m.pool = []; m.coverage = {};
    patchAi(m);
    S.streaming = false;
    if (curCtrl === ctrl) curCtrl = null;
    setBusy(false);
    persistSession();
    return;
  }
  // 业务范围外（2026-12-11）：模型判定与学业/选科/升学无关。
  // 与安全闸门同一套渲染口径——短回答、无依据链、不给报告入口。
  if (prep.out_of_scope && prep.scoped_reply) {
    m.text = prep.scoped_reply;
    m.done = true; m.streaming = false; m.thinking = false;
    m.safety = 'out_of_scope';
    m.evidence = []; m.pool = []; m.coverage = {};
    patchAi(m);
    S.streaming = false;
    if (curCtrl === ctrl) curCtrl = null;
    setBusy(false);
    persistSession();
    return;
  }
  // 年级口径冲突（ADR-0046）：以前直答/会话流会弹一张选项表单，而 DEEP 是顾问在对话里口头问，
  // 同一个问题两副面孔。2026-12-03 统一成对话里问：表单侧不再列它，这里先把问题挂成一条气泡，
  // 正常答案紧接着照出；家长下一句怎么说，由后端裁决识别。
  const gradeNote = String(prep.grade_conflict_note || '').trim();
  // flow 三态（ADR-0036）：生效形态 + 降级提示（专家不支持 DEEP / 急停）
  m.flow = prep.flow || 'auto';
  m.flowNote = prep.flow_note || '';
  if (m.flowNote) toast(m.flowNote);
  // 会话锚定（ADR-0049）：本场一旦以问诊形态开过口，后续轮固定 consult——
  // 中途关掉 DEEP 也不回退，形态与报告版本都按整场走。
  if (prep.flow === 'consult') {
    const cvf = curConv();
    if (cvf) { cvf.flowLock = 'consult'; persistSession(); }
  }
  // 问诊模式（ADR-0022）：轮次徽标数据 + 待决冲突（chat 侧带给顾问口头问「按哪个算」）
  m.consult = prep.consult || null;
  m.pendingConflict = prep.pending_conflict || '';
  if (prep.consult) {
    m.askRound = prep.consult.round;
    const cv0 = curConv();
    if (cv0) { cv0.consult = { round: prep.consult.round, closed: false }; persistSession(); }
  }
  // 记住这一轮问的是第几轮：作答后原样回传，后端据此决定还问不问
  if (prep.form && prep.form.round) m.askRound = prep.form.round;
  if (prep.post_form && prep.post_form.round) m.askRound = prep.post_form.round;
  m.question = question;
  m.extra = extra || {};
  // 对话里说的信息只留在本会话上下文，不回写档案——档案只能在档案页改
  const conv = curConv();
  if (conv && prep.session_context) {
    conv.ctx = Object.assign(conv.ctx || {}, prep.session_context);
    // Object.assign 只合并不删键：问诊冲突裁决后服务端已摘掉 _pending_conflict，
    // 前端不跟着删的话它会一直留在会话里，后续轮次被当成还没裁决过
    if (!("_pending_conflict" in prep.session_context)) delete conv.ctx._pending_conflict;
    persistSession();
  }
  // 年级口径问句先入会话，再让答案往下走：家长看到的是「先问一句，再给答案」
  if (gradeNote) {
    S.msgs.push({
      id: uid(), role: 'ai', agent: null, text: gradeNote,
      trace: [], done: true, thinking: false, streaming: false,
      question: '年级口径', gradeAsk: true,
    });
  }
  patchAi(m);

  // 缺关键信息时先停下来问，不再并行生成——避免白烧一次 token，也避免答完又重写。
  // 多轮问诊：作答之后如果模型还有必卡项没问到，会再下发一轮，这里不再限制「只能问一次」。
  if (prep.form && !skipForm) {
    m.awaitingForm = true;
    m.thinking = false; m.streaming = false; m.done = false; m.text = '';
    patchAi(m);
    S.streaming = false;
    if (curCtrl === ctrl) curCtrl = null;
    setBusy(false);
    persistSession();
    openSheet(m);
    return;
  }
  m.awaitingForm = false;
  if (prep.gate && prep.gate.status === 'blocked') {
    setTimeout(() => toast('时效校验未通过，已按最新可得年份作答'), 600);
  }

  try {
    const res = await fetch('/api/chat/stream', {
      method: 'POST',
      // 流式也带令牌（code-review P0-1）：这是唯一不走 api() 的请求，
      // 账号模式下漏带头 = 每次发消息必 401
      headers: Object.assign({ 'Content-Type': 'application/json' }, authHeaders()),
      signal: ctrl.signal,
      body: JSON.stringify({
        qid: qid, flow: deepFlow(),
        question: question, agent_id: prep.agent.id, slots: prep.slots,
        evidence: prep.evidence, coverage: prep.coverage,
        gate: prep.gate, kind: prep.kind, profile: S.profile,
        profile_mask: m.profileMask || [], answer_mode: m.answerMode || null,
        answer_note: m.answerNote || '',
        // 问诊模式（ADR-0022）：整场对话历史 + 轮次 + 待决冲突指令
        messages: consultMessages(), ask_round: askRound,
        consult_pending: m.pendingConflict || '',
        // 详细规划轮（ADR-0052）：生成侧同样要按原问题判型/组提示词
        deep_plan: m.deepPlan || null,
        // 通用入口多维度拆分（ADR-0085）：每路子问题 + 证据子集 + 子专家
        split: m.split || undefined,
      }),
    });
    if (res.status === 401) {
      // 令牌失效（code-review P0-1）：清登录态弹登录页，不让 401 只内联报错
      S.token = null; save(LS.token, null);
      showLogin();
      throw new Error('登录已过期，请重新登录');
    }
    if (!res.ok || !res.body) throw new Error('生成失败（' + res.status + '）');
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split('\n\n');
      buf = parts.pop();
      for (const part of parts) {
        const line = part.trim();
        if (!line.startsWith('data:')) continue;
        let obj;
        try { obj = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
        if (obj.error) { m.failed = true; m.errorMsg = obj.error; }
        if (obj.t) {
          if (m._turn !== turn) return;
          m.text += obj.t;
          m.thinking = false;
          scheduleRender(m);
        }
        // ADR-0088 G-12：服务端超长裁剪后整段替换正文（流式已发出的内容收不回）
        if (typeof obj.set === 'string') {
          if (m._turn !== turn) return;
          m.text = obj.set;
          m.thinking = false;
          scheduleRender(m);
        }
        if (obj.done) {
          // 问诊收口（服务端按固定收尾句识别）：停轮次徽标、轮次归零，下一个问题重开问诊
          if (obj.consult_closed) {
            m.consultClosed = true;
            m.askRound = 0;
            const cv = curConv();
            if (cv && cv.consult) { cv.consult.closed = true; }
            persistSession();
            updateReportRowVisibility();
          }
        }
      }
    }
  } catch (err) {
    if (err.name === 'AbortError' || m._turn !== turn) return;
    m.text += '\n\n> 生成中断：' + err.message;
  }

  if (m._turn !== turn) return;
  m.streaming = false; m.done = true; m.thinking = false;
  S.streaming = false;
  if (curCtrl === ctrl) curCtrl = null;
  setBusy(false);
  patchAi(m);
  persistSession();
  updateReportRowVisibility();
  // 条件类问题：标准已经答完，接着弹核对表；核对完提交后进缺口分析
  if (m.postForm && !m._postShown) {
    m._postShown = true;
    await openChecklist(m);
    return;
  }
  // 自动报告（?report=1）：直连生成，不弹补问——自动场景不该反过来追问家长
  if (S.autoReport && !m._reported && m.agent) { m._reported = true; genReport(m, ''); }
}

const renderQueue = new Map();
let rafId = null;
function scheduleRender(m) {
  renderQueue.set(m.id, m);
  if (rafId) return;
  rafId = requestAnimationFrame(() => {
    rafId = null;
    renderQueue.forEach(mm => {
      const el = $('.msg-ai[data-id="' + mm.id + '"] .md');
      if (el) {
        el.innerHTML = md2html(mm.text, refLinks(mm), mm.streaming) + (mm.streaming ? '<span class="caret"></span>' : '');
        const th = $('.msg-ai[data-id="' + mm.id + '"] .think');
        if (th && th.open) th.open = false;
        if (th) $('summary', th).innerHTML = '<span class="dot"></span>已完成深度思考';
      }
    });
    renderQueue.clear();
    const v = $('#view-chat');
    if (v) v.scrollTop = v.scrollHeight;
  });
}

function persistSession() {
  saveConv();
}

/* ---------------- 澄清表单 ---------------- */
let sheetState = null;

function openSheet(m) {
  if (!m.form) return;
  const f = m.form;
  const picked = {};
  const touched = {};
  sheetState = { m: m, picked: picked, touched: touched };

  // 每题都有默认答案，一律预选：家长认可就一路「下一步」，不同意的再改。
  // 判断层的默认值是从已经说过的信息推出来的，不是替家长做决定，所以也预选。
  (f.fields || []).forEach(fd => { if (fd.rec) picked[fd.key] = fd.rec; });
  const roundNote = f.round > 1
    ? '第 ' + f.round + ' 轮（最多 3 轮）：问的是上一轮答案牵出来的下一层，答完就出方案'
    : '这 ' + (f.fields || []).length + ' 件事是现在就能定的全部；每题都有默认答案，认可就点「下一步」';

  $('#sheet').innerHTML =
    '<h4>' + esc(f.title) + '</h4>'
    + (f.ack ? '<p class="sub">' + esc(f.ack) + '</p>' : '')
    + '<p class="sub">' + esc(f.hint) + '</p>'
    + '<div class="parallel-note"><span class="dot"></span>' + esc(roundNote) + '</div>'
    + (f.fields || []).map(fd => '<div class="f" data-key="' + esc(fd.key) + '">'
      + '<label>' + esc(fd.label)
      + (fd.rec ? '<i class="rec">' + (fd.layer === 'judge' ? '默认' : '推荐') + '</i>'
                : (fd.layer === 'judge' ? '<i class="rec">需要您定</i>' : '')) + '</label>'
      + (fd.why ? '<p class="why">' + esc(fd.why) + '</p>' : '')
      + (fd.type === 'text'
        ? '<input type="text" placeholder="' + esc(fd.placeholder || '') + '">'
        : '<div class="opts">'
          + (fd.options || []).map(o => '<button class="opt' + (o === fd.rec ? ' on' : '') + '" data-v="' + esc(o) + '">'
            + esc(o) + (o === fd.rec ? '<i class="rec">' + (fd.layer === 'judge' ? '默认' : '推荐') + '</i>' : '')
            + '</button>').join('')
          + '<button class="opt" data-v="">还不确定</button>'
          + '</div>')
      + '</div>').join('')
    + '<div class="sheet-foot"><button class="btn ghost" id="skipBtn">跳过</button>'
    + '<button class="btn primary" id="submitBtn">下一步</button></div>';

  $$('#sheet .opt').forEach(b => b.onclick = () => {
    const wrap = b.closest('.f');
    $$('.opt', wrap).forEach(x => x.classList.remove('on'));
    b.classList.add('on');
    const k = wrap.dataset.key;
    const v = b.dataset.v;
    touched[k] = true;
    if (v) picked[k] = v; else delete picked[k];
  });
  $('#sheetMask').classList.remove('hidden');
  $('#skipBtn').onclick = () => closeSheet(true);
  $('#submitBtn').onclick = async () => {
    $$('#sheet .f input').forEach(inp => {
      const k = inp.closest('.f').dataset.key;
      if (inp.value.trim()) { picked[k] = inp.value.trim(); touched[k] = true; }
    });
    $('#sheetMask').classList.add('hidden');
    const target = sheetState.m;
    if (!Object.keys(picked).length) { closeSheet(true); return; }
    // 这里必须传 skipForm=false：传 true 会把后端下发的下一轮追问直接吞掉，
    // 表现为「回答了第一轮就出答案，永远只有一轮」。轮次上限由后端 max_rounds 封顶。
    await runTurn(target, target.question, picked, false, false, touched);
  };
}
/* 条件类问题的第二轮：拿本轮资料抽核对项，抽不到就不弹表 */
async function openChecklist(m) {
  const ev = (m.evidence || []).slice(0, 4).map(e => ({
    id: e.id, title: e.title, content: String(e.content || '').slice(0, 300),
  }));
  let items = [];
  try {
    const r = await api('/api/checklist', { qid: m.qid, question: m.question, evidence: ev });
    items = (r && r.items) || [];
  } catch (e) { items = []; }
  if (!items.length) return;   // 资料里抽不到就不问，不生成通用清单
  m.form = {
    title: '对照一下您现在的情况',
    hint: '逐条点一下，缺的我来给补齐办法',
    round: 2,
    fields: items.map(it => ({
      key: '条件：' + it.key,
      label: it.label,
      type: 'select',
      options: ['已有', '没有', '不确定'],
      rec: '已有',
      layer: 'judge',
    })),
  };
  m.awaitingForm = true;
  openSheet(m);
}

function closeSheet(skip) {
  $('#sheetMask').classList.add('hidden');
  const target = sheetState && sheetState.m;
  if (!target || !target.awaitingForm) return;
  if (!skip) return;
  target.awaitingForm = false;
  toast('已按通用情况作答');
  // 跳过 = 不再追问：传 retry 让后端 force_answer，否则还会白跑一次 8—17s 的追问规划
  runTurn(target, target.question, {}, false, true, null, true);
}

// 点遮罩 = 跳过当前澄清表单；报告缺口三选一期间会被临时替换，见 askReportChoice
function onSheetMaskTap(e) { if (e.target.id === 'sheetMask') closeSheet(true); }
$('#sheetMask').onclick = onSheetMaskTap;

/* ---------------- 档案 ---------------- */
/* 幼儿园三档必须和 core/child.py 的 GRADE_SEQ 一致，否则算不出小升初 / 高考年份 */
const GRADES = ['幼儿园小班', '幼儿园中班', '幼儿园大班',
                '一年级', '二年级', '三年级', '四年级', '五年级', '六年级',
                '初一', '初二', '初三', '高一', '高二', '高三'];
const ROLES = ['爸爸', '妈妈', '爷爷', '奶奶', '姥姥', '姥爷', '其他'];
/* 家庭意向（2026-12-03 用户口径）：升学目标期待与兴趣培养目标都改多选；
   「兴趣方向」（体育/艺术/科技…）退役，不再显示也不编辑，旧档案里的值保留不动。 */
const SCHOOL_TYPE_OPTS = ['公办', '民办', '国际学校'];
/* 目标院校层次（2026-12-09 用户需求）：与「升学目标期待」（学校性质）是两组不同的事，
   单独一组多选。选项按国内主流层次说法排，最后留「还没确定」兜底。 */
const TIER_OPTS = ['清华北大', '985', '211', '双一流', '国际名校（藤校 / 牛津剑桥等）',
                   '港澳高校', '普通本科', '高职专科', '还没确定'];
const GOAL_OPTS = ['丰富课外生活', '为特长升学做准备', '缓解课内的学业压力，调节情绪',
                   '综合能力培养', '身边其他孩子都在学，不想孩子落后', '其他'];
const INVEST_OPTS = ['1万以内', '1-3万', '3-6万', '6-10万', '10万以上'];
/* 投资档位文案改过（旧值带空格与破折号，如「3—6 万」）：老档案下拉要能原样显示，
   否则一进编辑态 select 取到空值，存回去就把家长填过的档位清掉了。 */
const INVEST_ALIAS = { '1 万以内': '1万以内', '1—3 万': '1-3万', '3—6 万': '3-6万',
                       '6—10 万': '6-10万', '10 万以上': '10万以上' };
/* 主要目标第一项文案也改过（旧「丰富课外生活，培养孩子爱好」→ 新「丰富课外生活」）：
   同理必须归一化，否则选过旧第一项的档案读档点不亮，进一次编辑态存回就被清空 */
const MULTI_ALIAS = {
  schoolType: {},
  tier: {},          // 新增组，暂无旧文案需要归一化
  goal: { '丰富课外生活，培养孩子爱好': '丰富课外生活' },
};

/* ---------------- 成长档案 ---------------- */
let profSec = 'basic';
const profEdit = {};
/* 勾「其他」会触发整段重渲染（要展开自填框），面板会跟着收起；
   记下要重新展开的面板 id，渲染完再打开，交互上不打断家长。 */
let MS_REOPEN = '';

const PF_ICON = {
  basic: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><circle cx="12" cy="8" r="3.6"/><path d="M5 20c0-3.7 3.1-6.2 7-6.2s7 2.5 7 6.2"/></svg>',
  intent: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M4 11.2 12 4.5l8 6.7V19a1.4 1.4 0 0 1-1.4 1.4H5.4A1.4 1.4 0 0 1 4 19z"/><path d="M9.6 20.4v-6h4.8v6"/></svg>',
  potential: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><circle cx="12" cy="12" r="3.4"/><path d="M12 2.6v3M12 18.4v3M2.6 12h3M18.4 12h3"/></svg>',
};

const PF_SEGS = [
  { key: 'basic', name: '基本信息' },
  { key: 'intent', name: '家庭意向' },
  { key: 'potential', name: '兴趣潜能' },
];

/* 基本信息必填校验（2026-12-09 用户需求 4）：除「姓名」外全部必选。
   姓名按用户要求不设必填（可以是昵称，也可能家长暂时不想填），其余六项缺一不可。
   优先读编辑态 DOM 的实时值（用户可能刚选完还没落内存），拿不到再退回 c。
   返回缺失项的中文名（顿号连接），全部齐了返回空串。 */
function checkBasicRequired() {
  const c = activeChild();
  if (!c) return '';
  const dom = (sel) => {
    const el = document.querySelector(sel);
    return el ? String(el.value || '').trim() : '';
  };
  const req = [
    ['性别', dom('select[data-f="gender"]') || c.gender],
    ['您的身份', dom('select[data-f="role"]') || roleVal(c)],
    ['就读年级', dom('select[data-f="grade"]') || c.grade],
    ['省份', dom('#pfProvince') || c.province],
    ['市区', dom('#pfCity') || c.city],
    ['区 / 县', dom('#pfDistrict') || c.district],
  ];
  const miss = req.filter(p => !String(p[1] || '').trim()).map(p => p[0]);
  return miss.join('、');
}

/* 省-市-区县三级下拉（2026-12-09 用户需求 4） ----------------
   数据来自 data/pca.json（31 省 / 342 市 / 3056 区县，源 modood 行政区划）。
   首次进档案编辑态时异步加载；未加载完先只给「请选择」，加载完自动重渲染。
   直辖市在数据里多一层「市辖区」，这里保持与普通省同构、前端不做分支判断。 */
let PCA = null;          // { provinces: [{name, cities: [{name, districts: []}]}] }
let PCAState = 0;        // 0 未加载 / 1 加载中 / 2 已就绪 / -1 失败

function pcaLoad(cb) {
  if (PCAState === 2) { if (cb) cb(); return; }
  if (PCAState === 1) return;              // 在途，等它回来的那次 render
  if (PCAState === -1) return;             // 失败过就不再反复打
  PCAState = 1;
  fetch('/data/pca.json', { signal: undefined })
    .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
    .then(d => { PCA = d; PCAState = 2; if (cb) cb(); })
    .catch(() => { PCAState = -1; if (cb) cb(); });
}

/* 三级下拉的 <option> 生成。level=province 只要省；city 需要已选省；district 需要省市。 */
function pcaSelectHtml(level, cur, province, city) {
  const head = '<option value="">请选择</option>';
  if (!PCA) return head;
  if (level === 'province') {
    return head + PCA.provinces.map(p =>
      '<option' + (p.name === (cur || '') ? ' selected' : '') + '>' + esc(p.name) + '</option>').join('');
  }
  const p = PCA.provinces.find(x => x.name === (province || ''));
  if (!p) return head;
  if (level === 'city') {
    return head + p.cities.map(c =>
      '<option' + (c.name === (cur || '') ? ' selected' : '') + '>' + esc(c.name) + '</option>').join('');
  }
  const ct = p.cities.find(x => x.name === (city || ''));
  if (!ct) return head;
  return head + ct.districts.map(d =>
    '<option' + (d === (cur || '') ? ' selected' : '') + '>' + esc(d) + '</option>').join('');
}

/* 选省 → 重算市；选市 → 重算区县。用整段重渲染保证 option 与当前值一致。
   注意：改上级必须清空下级，否则会留下「广东省 / 杭州市」这种脏组合。 */
function bindPcaSelects() {
  const pv = $('#pfProvince'), ct = $('#pfCity'), dt = $('#pfDistrict');
  if (!pv) return;
  const c = activeChild();
  if (!c) return;
  // 这里才是真正的「编辑态已渲染」信号，加载要挂在这儿：引导弹窗等路径会
  // 直接把 profEdit.basic 置 true 再渲染，绕过了点「编辑」按钮那段，
  // 只在按钮里调 pcaLoad 会让省下拉永远是空的（2026-12-09 实测踩到）。
  if (PCAState === 0) {
    pcaLoad(() => { if (profEdit.basic) renderProfile(); });
  }
  pv.onchange = () => {
    c.province = pv.value; c.city = ''; c.district = '';
    renderProfile();
  };
  if (ct) ct.onchange = () => {
    c.city = ct.value; c.district = '';
    renderProfile();
  };
  if (dt) dt.onchange = () => { c.district = dt.value; };
}

/* 阅读态的一格：标签在上、值在下，空值显示横杠 */
function pfItem(label, value) {
  const raw = value === undefined || value === null ? '' : String(value).trim();
  return '<div class="pf-item"><span class="pf-k">' + esc(label) + '</span>'
    + (raw ? '<span class="pf-v">' + esc(raw) + '</span>' : '<span class="pf-v none">-</span>')
    + '</div>';
}

function pfCard(key, title, readHtml, editHtml) {
  const editing = !!profEdit[key];
  const btn = editHtml
    ? '<button class="pf-edit" data-pfedit="' + key + '">' + (editing ? '完成' : '编辑') + '</button>'
    : '';
  return '<div class="pf-card">'
    + '<div class="pf-head">' + PF_ICON[key] + '<b>' + title + '</b>' + btn + '</div>'
    + (editing ? '<div class="pf-editbox">' + editHtml + '</div>' : readHtml)
    + '</div>';
}

/* 删除一个孩子档案：不可恢复。至少保留一个；删的是当前孩子时自动切到相邻那个。
   档案整份 POST 回服务端，与「编辑→完成」走同一条写盘路径。 */
async function delKid(id) {
  const kids = S.profile.children || [];
  const k = kids.find(x => x.id === id);
  if (!k) return;
  if (kids.length <= 1) { toast('至少保留一个孩子档案'); return; }
  const info = [k.grade, [k.province, k.city, k.district].filter(Boolean).join('')].filter(Boolean).join('｜');
  if (!confirm('删除「' + (k.name || '孩子') + '」的档案？' + (info ? '\n' + info : '') + '\n删除后无法恢复。')) return;
  const idx = kids.findIndex(x => x.id === id);
  S.profile.children = kids.filter(x => x.id !== id);
  if (S.profile.activeId === id) {
    S.profile.activeId = S.profile.children[Math.max(0, idx - 1)].id;
  }
  Object.keys(profEdit).forEach(key => delete profEdit[key]);
  save(LS.profile, S.profile);
  if (S.online) { try { await api('/api/profile', S.profile); } catch (e) {} }
  renderKidChip(); renderProfile();
  toast('已删除');
}

function renderProfile() {
  const c = activeChild();
  const box = $('#view-profile');
  if (!c) { box.innerHTML = '<div class="blank">还没有孩子档案</div>'; return; }

  if (!PF_SEGS.some(x => x.key === profSec)) profSec = 'basic';
  const it = c.intention || {};

  const seg = '<div class="pf-seg">' + PF_SEGS.map(x =>
    '<button data-pfsec="' + x.key + '"' + (x.key === profSec ? ' class="on"' : '') + '>' + x.name + '</button>'
  ).join('') + '</div>';

  const kids = '<div class="pf-kids">'
    + S.profile.children.map(k =>
        '<span class="kid-wrap">'
        + '<button class="chip' + (k.id === c.id ? ' on' : '') + '" data-kid="' + k.id + '">' + esc(k.name || '孩子') + '</button>'
        + (S.profile.children.length > 1
            ? '<button class="kid-del" data-delkid="' + k.id + '" title="删除这个孩子" aria-label="删除这个孩子">×</button>'
            : '')
        + '</span>'
      ).join('')
    + '<button class="chip-circle" id="addKid" title="添加孩子">+</button></div>';

  const demo = c.demo
    ? '<div class="pf-card" style="background:#fdf3e2;box-shadow:none;padding:11px 14px 12px">'
      + '<span style="font-size:13px;color:#6f4708;line-height:1.65">当前是示例档案，改成真实信息回答会更贴合，'
      + '尤其是「区 / 县」——政策按区县执行。</span></div>'
    : '';

  let body = '';

  if (profSec === 'basic') {
    let basicRead = '<div class="pf-grid">'
      + pfItem('姓名 / 昵称', c.name) + pfItem('性别', c.gender) + pfItem('您的身份', roleVal(c))
      + pfItem('就读年级', c.grade) + pfItem('省份', c.province) + pfItem('市区', c.city)
      + pfItem('区 / 县', c.district)
      + '</div>';
    const learned = c.learned || {};
    const lk = Object.keys(learned).filter(k => learned[k] && learned[k].v);
    if (lk.length) {
      basicRead += '<div class="pf-split"></div>'
        + '<div class="pf-sub">咨询中记录（已用于后续回答，不必重复填写）</div>'
        + '<div class="pf-grid two">'
        + lk.map(k => pfItem(learned[k].label || k, learned[k].v)).join('')
        + '</div>';
    }
    body = pfCard('basic', '基本信息', basicRead,
      field('姓名 / 昵称', '<input data-f="name" value="' + esc(c.name) + '" placeholder="可以是昵称">')
      + field('性别', select('gender', ['男', '女'], c.gender))
      + field('您的身份', select('role', ROLES, roleVal(c)))
      + field('就读年级', select('grade', GRADES, c.grade))
      + field('省份', '<select data-f="province" id="pfProvince">' + pcaSelectHtml('province', c.province) + '</select>')
      + field('市区', '<select data-f="city" id="pfCity">' + pcaSelectHtml('city', c.city, c.province) + '</select>')
      + field('区 / 县', '<select data-f="district" id="pfDistrict">' + pcaSelectHtml('district', c.district, c.province, c.city) + '</select>')
      + '<p class="pf-note" id="pfReqNote">以上全部为必选项，填完才能保存。</p>'
    );
  }

  if (profSec === 'intent') {
    /* 2026-12-09 用户口径：5 项——升学目标期待（学校性质，多选）、目标院校层次（多选，
       985/211/双一流/清北/国际名校等）、目标学校（自由填）、兴趣培养方向主要目标
       （多选，选「其他」可自由填）、资金投入（选择）。
       「省级以上赛事奖项」按要求删除（2026-12-09），旧档案里的 awards 值保留不动、
       不再显示也不再写回——避免老档案被清掉。
       「其他」是唯一带自由文本的选项：勾上才展开输入框，读档时显示填的文字而不是「其他」两个字。 */
    body = pfCard('intent', '家庭意向',
      '<div class="pf-grid">'
      + pfItem('升学目标期待', it.schoolType) + pfItem('目标院校层次', it.tier)
      + pfItem('目标学校', it.school)
      + pfItem('兴趣培养主要目标', goalText(it)) + pfItem('资金投入', it.invest)
      + '</div>'
      + '<p class="pf-note">这部分决定回答的取向，没想好可以留空，之后随时补。</p>',
      field('升学目标期待（可多选）', multiSelect('schoolType', 'pfSchoolType', SCHOOL_TYPE_OPTS, it.schoolType, '请选择学校性质'), true)
      + field('目标院校层次（可多选）', multiSelect('tier', 'pfTier', TIER_OPTS, it.tier, '请选择院校层次'), true)
      + field('目标学校名称', '<input data-i="school" value="' + esc(it.school) + '" placeholder="下一阶段准备冲刺的学校">')
      + field('兴趣培养方向主要目标（可多选）', multiSelect('goal', 'pfGoal', GOAL_OPTS, it.goal, '请选择培养目标'), true)
      + (hasOther(it.goal)
          ? field('其他目标', '<input data-i="goalOther" value="' + esc(it.goalOther) + '" placeholder="请填写您的目标">')
          : '')
      + field('近一年课外教育投入', select('i.invest', INVEST_OPTS, it.invest))
    );
  }

  if (profSec === 'potential') {
    const done = !!c.potential;
    body = pfCard('potential', '兴趣潜能',
      '<div class="tc">'
      + '<div class="tc-main">'
      + '<b>兴趣与潜能测评</b>'
      + '<div class="tc-meta">5~10 分钟 · 结果自动回填档案，后续咨询直接复用</div>'
      + '<button class="tc-btn" id="mockTest">' + (done ? '重新测评' : '去测评') + '</button>'
      + '</div><div class="tc-art">' + PF_ICON.potential + '</div></div>'
      + '<p class="pf-note">' + (done ? esc(c.potential) : '兴趣类型：待完成测评分析') + '</p>',
      null);
  }

  box.innerHTML = seg + kids + demo + '<div data-pfbody>' + body + '</div>' + '<div style="height:16px"></div>';

  /* 切换分段：先把当前编辑中的内容落袋，避免丢改动 */
  $$('#view-profile [data-pfsec]').forEach(b => b.onclick = () => {
    if (profEdit[profSec]) { collectProfile(); profEdit[profSec] = false; }
    profSec = b.dataset.pfsec;
    renderProfile();
  });

  $$('#view-profile .chip[data-kid]').forEach(b => b.onclick = () => {
    S.profile.activeId = b.dataset.kid;
    save(LS.profile, S.profile);
    renderKidChip(); renderProfile();
  });

  $('#addKid').onclick = () => {
    const kid = {
      id: 'k' + Date.now().toString(36), name: '孩子' + (S.profile.children.length + 1), gender: '男', role: '',
      grade: '三年级', province: '', city: '', district: '',
      intention: {}, potential: '',
    };
    S.profile.children.push(kid);
    S.profile.activeId = kid.id;
    save(LS.profile, S.profile); renderKidChip(); renderProfile();
  };

  $$('#view-profile [data-delkid]').forEach(b => b.onclick = (e) => {
    e.stopPropagation();
    delKid(b.dataset.delkid);
  });

  /* 编辑 / 完成：点完成才写盘并同步服务端 */
  $$('#view-profile [data-pfedit]').forEach(b => b.onclick = async () => {
    const key = b.dataset.pfedit;
    if (!profEdit[key]) {
      profEdit[key] = true;
      // 进基本信息编辑态要省市下拉数据；没就绪先渲染占位、加载完再重渲染一次
      if (key === 'basic' && PCAState !== 2) {
        pcaLoad(() => { if (profEdit.basic) renderProfile(); });
      }
      renderProfile(); return;
    }
    // 基本信息全项必填（2026-12-09 用户需求 4）：缺一项就不让保存，并指出是哪一项。
    // 顺序很重要：先把 DOM 里用户刚改的值收回 c 再校验——否则下拉刚选完还没
    // 落内存就校验，会拿旧值判成「没填」（2026-12-09 实测踩到）。
    if (key === 'basic') {
      collectProfile();
      const miss = checkBasicRequired();
      if (miss) { toast('请补全：' + miss); return; }
    }
    collectProfile();
    profEdit[key] = false;
    if (S.online) { try { await api('/api/profile', S.profile); } catch (e) {} }
    save(LS.profile, S.profile);
    renderKidChip();
    renderProfile();
    toast('已保存');
  });

  // 省市联动：编辑态才有这三个 select，绑定要放在渲染之后
  bindPcaSelects();

  const mt = $('#mockTest');
  if (mt) mt.onclick = () => {
    const types = ['动手实践型', '逻辑分析型', '语言表达型', '艺术感知型'];
    const t = types[Math.floor(Math.random() * types.length)];
    c.potential = '兴趣类型：' + t + '（示例结果，正式测评接入后替换）';
    c.demo = c.demo || false;
    save(LS.profile, S.profile);
    renderProfile();
    toast('已回填到档案');
  };

  /* 家庭意向多选下拉：点选项切换勾选，面板保持展开（连着勾多项不用反复点开）；
     触发器文字与「其他」自填框要跟着变，所以每次都重渲染。
     重渲染后面板会收起，这里记下当前打开的面板，渲染完再展开回去。 */
  $$('#view-profile .ms-opt').forEach(b => b.onclick = (e) => {
    e.stopPropagation();
    b.classList.toggle('on');
    const key = b.dataset.k || '';
    const msId = b.closest('.ms') ? b.closest('.ms').id : '';
    collectProfile();
    if (key === 'goal') {
      MS_REOPEN = msId;
      renderProfile();
    } else {
      // 只更新触发器文字，不整段重渲染（避免面板闪一下又收起）
      const box = b.closest('.ms');
      const trig = box && box.querySelector('.ms-label');
      const picked = Array.from(box.querySelectorAll('.ms-opt.on')).map(x => x.dataset.iv);
      if (trig) {
        trig.textContent = picked.length ? picked.join('、') : '请选择（可多选）';
        box.querySelector('[data-mstrigger]').classList.toggle('empty', !picked.length);
      }
    }
  });
  bindMultiSelects();
  // 上一步因勾「其他」触发的重渲染：把原来那个面板重新展开
  if (MS_REOPEN) {
    const rb = $('#' + MS_REOPEN);
    if (rb) { const p = rb.querySelector('[data-mspanel]'); if (p) p.hidden = false; }
    MS_REOPEN = '';
  }

  /* 输入即时落内存，避免切段丢改动；其余 input/select 直接收集即可。
     省市县三个下拉必须排除：它们有自己的联动处理器（bindPcaSelects 里挂的），
     这里无条件覆盖会把联动冲掉——改省后市/区县不跟着变（2026-12-09 实测踩到）。 */
  $$('#view-profile input, #view-profile select').forEach(el => {
    if (el.id === 'pfProvince' || el.id === 'pfCity' || el.id === 'pfDistrict') return;
    el.onchange = () => { collectProfile(); };
  });
}

function field(label, inner, wide) {
  return '<div class="field' + (wide ? ' wide' : '') + '"><label>' + esc(label) + '</label>' + inner + '</div>';
}
/* 家庭意向多选下拉（2026-12-09 用户要求「家庭意向都要改成下拉选择」）：
   视觉/交互是下拉——收起时只显示一行「已选：公办、民办」或占位文字，点开弹出选项面板，
   可勾多项；点面板外或再点触发器收起。取值仍存成「公办、民办」顿号串，与旧数据、
   collectProfile 的 INTENT_MULTI 整组收集完全兼容（换的是控件，不是数据格式）。
   id 保持在容器上（pfSchoolType 等），collectProfile 靠它读 .opt.on。 */
function multiSelect(key, id, opts, val, placeholder) {
  const on = normMulti(key, val);
  // 档案里可能有旧文案/自填值不在选项表里：补进选项列表，否则一编辑就丢
  const all = opts.slice();
  on.forEach(v => { if (v && all.indexOf(v) < 0) all.push(v); });
  const picked = on.filter(Boolean);
  const label = picked.length ? picked.join('、') : (placeholder || '请选择（可多选）');
  return '<div class="ms" id="' + id + '" data-mskey="' + key + '">'
    + '<button type="button" class="ms-trigger' + (picked.length ? '' : ' empty') + '" data-mstrigger>'
    + '<span class="ms-label">' + esc(label) + '</span>'
    + '<svg viewBox="0 0 12 12" width="10" height="10" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M2.5 4.5 6 8l3.5-3.5"/></svg>'
    + '</button>'
    + '<div class="ms-panel" data-mspanel hidden>' + all.map(o =>
        '<button type="button" class="ms-opt' + (on.indexOf(o) >= 0 ? ' on' : '') + '"'
        + ' data-k="' + key + '" data-iv="' + esc(o) + '">'
        + '<span class="ms-tick">✓</span>' + esc(o) + '</button>'
      ).join('') + '</div>'
    + '</div>';
}

/* 多选下拉的展开/收起与勾选。渲染后统一挂一次。 */
function bindMultiSelects() {
  $$('#view-profile .ms').forEach(box => {
    const trigger = box.querySelector('[data-mstrigger]');
    const panel = box.querySelector('[data-mspanel]');
    if (!trigger || !panel) return;
    trigger.onclick = (e) => {
      e.stopPropagation();
      const open = !panel.hidden;
      // 同一时间只开一个，避免多个面板叠在一起互相遮挡
      $$('#view-profile .ms-panel').forEach(p => { p.hidden = true; });
      panel.hidden = open;
    };
    // 点面板内部不冒泡到 document 的「点外面关闭」
    panel.onclick = (e) => e.stopPropagation();
  });
  if (!bindMultiSelects._docBound) {
    bindMultiSelects._docBound = true;
    document.addEventListener('click', () => {
      $$('#view-profile .ms-panel').forEach(p => { p.hidden = true; });
    });
  }
}

/* 意向里的多选组：id ↔ 写回键。收集按整组重算，没勾就是空串（要能清掉旧值）。 */
const INTENT_MULTI = [['pfSchoolType', 'schoolType'], ['pfTier', 'tier'], ['pfGoal', 'goal']];
function chipsOn(val) {
  return String(val || '').split(/[、,，]/).map(s => s.trim()).filter(Boolean);
}
/* 旧文案归一化：必须先做整值匹配再按分隔符切——旧选项「丰富课外生活，培养孩子爱好」
   自带逗号，直接切会碎成两段、别名表对不上号。 */
function normMulti(key, val) {
  const alias = MULTI_ALIAS[key] || {};
  const whole = alias[String(val || '').trim()];
  return chipsOn(whole !== undefined ? whole : val).map(v => alias[v] || v);
}
/* 多选里勾了「其他」才展开自由填写框；历史单选值 '其他' 同样算勾上 */
function hasOther(val) {
  return chipsOn(val).indexOf('其他') >= 0;
}
/* 阅读态：勾了「其他」的那一格显示家长自己填的文字，而不是「其他」两个字；
   旧文案选项经别名归一化后再显示（存档值不动，只是显示与编辑用新口径） */
function goalText(it) {
  const parts = normMulti('goal', (it || {}).goal);
  if (!parts.length) return '';
  const other = String((it || {}).goalOther || '').trim();
  return parts.map(p => (p === '其他' && other) ? other : p).join('、');
}
/* 老档案里的「家长 / 其他监护人」已不在选项里，渲染时当未填，免得下拉与读档显示打架 */
function roleVal(c) {
  const r = (c && c.role) || '';
  return ROLES.indexOf(r) >= 0 ? r : '';
}
/* 老档案里投资档位是旧文案（「3—6 万」），不在新选项里也要能显示，
   否则一进编辑态 select 取空值、存回去就把家长填过的档位清掉 */
function select(key, opts, val) {
  const v = String(val || '').trim();
  const alias = key.startsWith('i.') && key === 'i.invest' && INVEST_ALIAS[v] ? INVEST_ALIAS[v] : v;
  const options = opts.slice();
  if (alias && options.indexOf(alias) < 0) options.push(alias);
  return '<select data-' + (key.startsWith('i.') ? 'i' : 'f') + '="' + key.replace('i.', '') + '">'
    + '<option value="">请选择</option>'
    + options.map(o => '<option' + (o === alias ? ' selected' : '') + '>' + esc(o) + '</option>').join('')
    + '</select>';
}

function collectProfile() {
  const c = activeChild();
  if (!c) return;
  $$('#view-profile input[data-f],#view-profile select[data-f]').forEach(el => { c[el.dataset.f] = el.value.trim(); });
  $$('#view-profile input[data-i],#view-profile select[data-i]').forEach(el => {
    c.intention = c.intention || {}; c.intention[el.dataset.i] = el.value.trim();
  });
  /* 多选组（升学目标期待 / 院校层次 / 兴趣培养主要目标）：整组重算，没勾就是空串。
     只在编辑态（元素在页面上）才动，切到别的分段不能顺手清掉。
     选择器兼容两套控件：.ms-opt 是 2026-12-09 起的多选下拉，
     .opt 是改造前的 chips（桩测试与旧页面缓存都可能还在用）。 */
  INTENT_MULTI.forEach(pair => {
    const box = $('#' + pair[0]);
    if (!box || typeof box.querySelectorAll !== 'function') return;
    c.intention = c.intention || {};
    let on = box.querySelectorAll('.ms-opt.on');
    if (!on || !on.length) {
      const legacy = box.querySelectorAll('.opt.on');
      if (legacy && legacy.length) on = legacy;
    }
    c.intention[pair[1]] = Array.from(on || []).map(b => b.dataset.iv).join('、');
  });
  if (c.demo && c.name !== '示例孩子') c.demo = false;
  save(LS.profile, S.profile);
}

/* ---------------- 报告 ---------------- */
let readerRepId = null;   // 预览层当前展示的是哪一份，删它时要能顺手关掉

// 报告链（ADR-0045）：点「生成规划报告」→ 先盘点（定主题 + 九板块缺口 + 补问，
// 一轮 ≤3 条、总 ≤2 轮由后端硬卡）→ 家长回答或跳过 → 按主题重检索 → 九板块报告，
// 会话内覆盖式重生成。
// 2026-12-03 修正：报告入口由「用户决定」（原始需求）——随时可点。
// 分流口径（避免与 DEEP 重复）：**问诊会话一律不盘点补问**——剧本本身就在为报告
// 攒信息，再弹一套补问等于把孩子问两遍（实测盘点问题与问诊追问高度重合）；
// 缺的板块由报告缺板明示兜底。补问只属于直答会话（一问一答，没人问过缺口）。
async function makeReport(m) {
  if (!S.online) { toast('未连接本地服务'); return; }
  if (S.reporting) { toast('报告正在生成，请稍候'); return; }
  // 入口统一在 S.reporting 里加锁，防止补问/生成两次点击并发起两轮
  S.reporting = true;
  updateReportRowVisibility();
  try {
    // 统一口径（2026-12-03 修正）：不管直答还是问诊，点报告都先盘点——
    // 问诊中途点也不例外（问诊还没问完，缺口一定在，正好让家长决定补不补）。
    // 盘点 prompt 已规定「对话里说过的、档案里有的，一律不算」，不会把问诊问过的再问一遍。
    const conv = curConv();
    const p = await api('/api/report/prepare', {
      qid: m.qid || '', question: m.question || '', agent_id: (m.agent && m.agent.id) || 'general',
      slots: m.slots || {}, profile: S.profile, messages: consultMessages(),
      report_round: 0,
    });
    if (p && p.asks && p.asks.length) {
      // 缺口多时先问家长「要不要补齐」——纯知识题往往八块全空，直接连问 6 条
      // 会变成盘问。决定权在家长：补齐→逐轮补问；不补→直接出报告、缺板明示。
      const empty = (p.empty || []).length;
      const covered = (p.covered || []).length;
      // 没有缺口就不必问家长（后端口径：asks 存在即还需确认信息），直接进补问
      const choice = empty <= 0 ? 'fill' : await askReportChoice(covered, empty);
      if (choice === 'cancel') { toast('已取消，这次不出报告'); return; }
      if (choice === 'skip') { await genReport(m, (p && p.topic) || '', true); return; }
      if (conv) { conv.report = { round: p.round || 1, pending: true, topic: p.topic || '', srcId: m.id }; persistSession(); }
      showReportAsks(p);
      return;
    }
    await genReport(m, (p && p.topic) || '', true);
  } catch (e) {
    toast('报告生成失败：' + e.message);
  } finally {
    S.reporting = false;
    updateReportRowVisibility();
  }
}

// 缺口确认（2026-12-03 二次修正）：盘点发现缺口时，先在页面内让家长三选一。
// 上一版用的是原生 confirm：一是外观是浏览器系统弹窗，跟产品完全两个样；
// 二是「取消」在系统弹窗里的直觉是“什么都别做”，而旧实现拿它当“跳过补问照样出报告”，
// 家长点了取消还弹出报告。现在把三种意图拆成三个独立按钮，取消 = 这次真的不出报告。
//   fill   先补问 1—2 轮（每轮 ≤3 问，都带推荐答案）再出报告
//   skip   按现有信息直接出报告，没聊到的板块写明「本次对话未涉及」
//   cancel 关掉，回到对话继续聊
function askReportChoice(covered, empty) {
  return new Promise(resolve => {
    const head = covered > 0
      ? '这场对话已经能写进报告里的 ' + covered + ' 块，还有 ' + empty + ' 块没有信息。'
      : '这场对话还没覆盖报告里的任何一块（共 ' + empty + ' 块缺信息）。';
    const opts = [
      { k: 'fill', t: '先补齐再出报告', cls: ' primary',
        d: '我再问 1—2 轮，每轮最多 3 个问题、都带推荐答案，补齐后出一份完整报告。' },
      { k: 'skip', t: '按现在的内容直接生成', cls: '',
        d: '没聊到的板块在报告里写明「本次对话未涉及」。' },
      { k: 'cancel', t: '先不出报告', cls: ' ghost',
        d: '回到对话接着聊，信息够了再点「生成规划报告」。' },
    ];
    $('#sheet').innerHTML = '<h4>报告还差几块信息</h4>'
      + '<p class="sub">' + esc(head) + '您想怎么处理？</p>'
      + opts.map(o => '<button class="rc-opt' + o.cls + '" data-k="' + o.k + '">'
        + '<b>' + esc(o.t) + '</b><small>' + esc(o.d) + '</small></button>').join('');
    $('#sheetMask').classList.remove('hidden');
    const done = (k) => {
      $('#sheetMask').classList.add('hidden');
      $('#sheetMask').onclick = onSheetMaskTap;   // 还原澄清表单那套（点遮罩 = 跳过）
      resolve(k);
    };
    $$('#sheet .rc-opt').forEach(b => { b.onclick = () => done(b.dataset.k); });
    // 点遮罩当「放弃」处理，绝不能像原生 confirm 那样默默按“继续”走
    $('#sheetMask').onclick = (e) => { if (e.target.id === 'sheetMask') done('cancel'); };
  });
}

// 补问气泡：正文列出问题与推荐答案，家长直接回复即可；「跳过」走消息上的按钮
function showReportAsks(p) {
  const nums = ['一', '二', '三'];
  const lines = (p.asks || []).map((a, i) => nums[i] + '、' + a.label + (a.rec ? '（推荐：' + a.rec + '）' : ''));
  S.msgs.push({
    id: uid(), role: 'ai', agent: null, text: '',
    trace: [], done: false, thinking: false, streaming: true,
    question: '报告补问', reportAsk: true,
  });
  const m = S.msgs[S.msgs.length - 1];
  m.text = '生成报告前，还想跟您确认几件事（回复一句即可，可以说「都按推荐」）：\n' + lines.join('\n');
  m.streaming = false; m.done = true;
  renderMsgs();
  persistSession();
  updateReportRowVisibility();
}

// 家长答完补问：用户消息已入历史（send 拦截），这里带新历史进第二轮盘点；
// 总轮数 ≤2 由后端硬卡——第二轮盘点不再出补问，直接生成
async function reportAnswer() {
  const conv = curConv();
  if (!conv || !conv.report) return;
  const src = S.msgs.find(x => x.id === conv.report.srcId) || {};
  try {
    S.reporting = true;
    const p = await api('/api/report/prepare', {
      qid: src.qid || '', question: src.question || '', agent_id: (src.agent && src.agent.id) || 'general',
      slots: src.slots || {}, profile: S.profile, messages: consultMessages(),
      report_round: conv.report.round || 1,
    });
    if (p && p.asks && p.asks.length) {
      conv.report.round = p.round || (conv.report.round + 1);
      if (p.topic) conv.report.topic = p.topic;
      persistSession();
      showReportAsks(p);
      return;
    }
    conv.report.pending = false;
    persistSession();
    await genReport(src, (p && p.topic) || conv.report.topic || '', true);
  } catch (e) {
    toast('报告生成失败：' + e.message);
  } finally {
    S.reporting = false;
    updateReportRowVisibility();
  }
}

// 跳过补问：按现有信息直接生成，缺的板块报告里明示
async function skipReportAsks() {
  const conv = curConv();
  if (!conv || !conv.report || !conv.report.pending) return;
  if (S.reporting) { toast('报告正在生成，请稍候'); return; }
  const src = S.msgs.find(x => x.id === conv.report.srcId) || {};
  conv.report.pending = false;
  persistSession();
  updateReportRowVisibility();
  S.reporting = true;
  try {
    await genReport(src, conv.report.topic || '', true);
  } finally {
    S.reporting = false;
    updateReportRowVisibility();
  }
}

// 报告生成本体（问诊版 ADR-0022 与直答版 ADR-0045 共用入口）：
// convId 记会话归属——同会话重生成覆盖旧报告，不做版本历史
// locked=true 表示调用方已持有 S.reporting 锁（makeReport 入口），这里不再重复加锁
async function genReport(m, topic, locked) {
  if (!S.online) { toast('未连接本地服务'); return; }
  if (!locked && S.reporting) { toast('报告正在生成，请稍候'); return; }
  toast('正在整理规划报告，稍等片刻…');
  const hold = !locked;          // 只有自己加的锁才由自己释放
  try {
    if (hold) S.reporting = true;
    const r = await api('/api/report', {
      // agent_id 必须带：后端缺省走 general，报告会按“通用专家”而不是当前专家生成（server.py /api/report）
      qid: m.qid || '', flow: m.flow || deepFlow(), question: m.question, agent_id: (m.agent && m.agent.id) || 'general', slots: m.slots || {},
      evidence: m.evidence || [], gate: m.gate || {}, kind: m.kind || 'GENERAL', profile: S.profile,
      // 整场对话生成九板块 Markdown 详版（ADR-0022 问诊版 / ADR-0045 直答版）；
      // topic 是盘点定的主题，直答版按它重检索
      messages: consultMessages(), topic: topic || '',
    });
    const rep = r.report;
    const conv = curConv();
    rep.id = uid();
    rep.createdAt = Date.now();
    rep.convId = conv ? conv.id : '';
    // 会话内覆盖：同会话旧报告移除（ADR-0045：不做版本历史，头部带生成时间）
    const old = rep.convId ? S.reports.findIndex(x => x.convId === rep.convId) : -1;
    if (old >= 0) S.reports.splice(old, 1);
    S.reports.unshift(rep);
    save(LS.reports, S.reports);
    renderReports();
    openReader(rep);
    if (conv && conv.report) { conv.report = null; persistSession(); }
  } catch (e) {
    toast('报告生成失败：' + e.message);
  } finally {
    if (hold) { S.reporting = false; updateReportRowVisibility(); }
  }
}

function renderReports() {
  const box = $('#view-report');
  const list = S.reports || [];
  box.innerHTML = '<div class="sec"><h3>我的报告</h3>'
    + (list.length
      ? '<div class="rep-list">' + list.map(r =>
        '<div class="rep-item" data-id="' + r.id + '">'
        + '<div class="rep-main" data-id="' + r.id + '"><b>' + esc(r.title) + '</b><small>'
        + esc(r.agent || '') + ' · ' + esc(r.child_brief || '') + ' · ' + new Date(r.createdAt).toLocaleString('zh-CN', { hour12: false }) + '</small></div>'
        + '<button class="rep-del" data-id="' + r.id + '" title="删除这份报告" aria-label="删除这份报告">'
        + '<svg viewBox="0 0 12 12" width="11" height="11" fill="none" stroke="currentColor" '
        + 'stroke-width="1.5" stroke-linecap="round"><path d="M2.6 2.6l6.8 6.8M9.4 2.6l-6.8 6.8"/></svg>'
        + '</button></div>').join('') + '</div>'
      : '<div class="card"><div class="blank">还没有报告。<br>在任意一条回答下点「生成规划报告」，就会先看看还缺什么信息，然后给出可导出 PDF 的规划报告。</div></div>')
    + '</div>'
    + '<div class="sec"><h3>说明</h3><div class="card"><div class="card-body"><p class="hintline">报告保留正文与免责说明，导出为 PDF 后可打印或转发。所有报告仅保存在本机浏览器。</p></div></div></div>'
    + '<div style="height:14px"></div>';

  $$('.rep-main', box).forEach(el => el.onclick = () => {
    const rep = S.reports.find(r => r.id === el.dataset.id);
    if (rep) openReader(rep);
  });
  $$('.rep-del', box).forEach(el => el.onclick = (e) => {
    e.stopPropagation();
    delReport(el.dataset.id);
  });
}

// 删除一份报告：只删本地这一条，正打开着的预览顺手关掉，避免停留在已删内容上
function delReport(id) {
  const r = (S.reports || []).find(x => x.id === id);
  if (!r) return;
  const when = new Date(r.createdAt || Date.now()).toLocaleString('zh-CN', { hour12: false });
  if (!confirm('删除报告「' + (r.title || '未命名') + '」？\n生成于 ' + when + '，删除后无法恢复。')) return;

  S.reports = S.reports.filter(x => x.id !== id);
  save(LS.reports, S.reports);
  if (readerRepId === id) { $('#reader').classList.add('hidden'); readerRepId = null; }
  renderReports();
  toast('已删除');
}

// 报告末尾的“参考资料”（2026-12-01 修订）：只列真实存在的官方公开文件。
// 证据是检索片段，一份文件常被切成好几段，直接按证据逐条列会把同一份文件重复列十几次；
// 这里按链接合并成一份文件一条，条号沿用该文件第一次出现的角标号，正文角标 [n] 仍逐条指回原文件。
// 机关/年份/文号优先取清单里那份文件自己的字段（e.links[0]），没有才退回片段字段。
// 完全没有官方链接的报告不出现这一节，也不留空壳。
function refList(evidence) {
  const byUrl = new Map();
  (evidence || []).forEach(e => {
    const lk = (e.links || [])[0];
    if (!lk || !lk.url) return;
    let it = byUrl.get(lk.url);
    if (!it) { byUrl.set(lk.url, it = { no: e.id, title: lk.title || e.title || '', url: lk.url, org: '', date: '', docNo: '' }); }
    if (!it.org && e.org) it.org = e.org;
    if (!it.date && e.publish_date) it.date = String(e.publish_date).slice(0, 10);
    if (!it.docNo && lk.no) it.docNo = lk.no;
    if (!it.docNo && e.doc_no) it.docNo = e.doc_no;
  });
  const items = [...byUrl.values()];
  if (!items.length) return '';
  // 片段标题是章节名（“1.3 北京 20 种组合速览”），对家长没意义；有清单里的正式文件名时只留文件名做 title 提示。
  return '<h2>参考资料</h2>' + items.map(it => {
    const tip = it.title && it.title !== it.docNo ? ' title="' + esc(it.title) + '"' : '';
    const label = it.docNo || it.title || '查看原文';
    return '<p style="font-size:13.5px;color:#5e6e7e">[' + it.no + '] <a class="lnk" href="' + esc(it.url) + '" target="_blank" rel="noopener"' + tip + '>' + esc(label) + '</a>'
      + (it.org ? '\u3000机关：' + esc(it.org) : '') + (it.date ? '\u3000发布：' + esc(it.date) : '') + '</p>';
  }).join('');
}
function openReader(rep) {
  $('#readerTitle').textContent = rep.title || '报告';
  // 问诊版报告（ADR-0022）：md_body 是九板块 Markdown 正文，走零符号渲染 + 角标超链接
  if (rep.format === 'consult' && rep.md_body) return openConsultReader(rep);
  const secs = (rep.sections || []).map(s => '<h2>' + esc(s.heading) + '</h2>' + md2html(s.body, null)).join('');
  const plan = (rep.plan || []).length
    ? '<h2>分阶段行动</h2><table><thead><tr><th>阶段</th><th>重点</th><th>具体动作</th></tr></thead><tbody>'
    + rep.plan.map(p => '<tr><td>' + esc(p.phase) + '</td><td>' + esc(p.focus) + '</td><td>' + esc(p.actions) + '</td></tr>').join('')
    + '</tbody></table>' : '';
  // 只展示有官方公开链接的依据，内部无链接资料不进清单、不暗示有来源（详见 refList）；日志里完整保留 rep.evidence。
  const ev = refList(rep.evidence);
  const gate = rep.gate && rep.gate.status === 'blocked'
    ? '<p style="background:#fbeceb;color:#8a2b26;padding:8px 10px;border-radius:8px;font-size:13.5px">时效提示：目标年份 ' + rep.gate.target + ' 年，检索资料最新至 ' + (rep.gate.newest || '—') + ' 年，本报告未包含该年度政策。</p>' : '';

  $('#readerBody').innerHTML = '<div class="wm">' + esc(rep.watermark || '') + '</div>'
    + '<div class="doc"><h1>' + esc(rep.title) + '</h1>'
    + '<div class="meta"><span>' + esc(rep.child_brief || '') + '</span><span>主责：' + esc(rep.agent || '') + '</span><span>生成于 ' + esc(rep.generated_at || new Date(rep.createdAt).toLocaleString('zh-CN', { hour12: false })) + '</span></div>'
    + (rep.summary ? '<p style="color:#5e6e7e">' + esc(rep.summary) + '</p>' : '')
    + gate + secs + plan + (rep.first_step ? '<h2>先做一件事</h2><p>' + esc(rep.first_step) + '</p>' : '')
    + ev
    + '<div class="foot">' + esc(rep.disclaimer || '') + '<br>' + esc(rep.watermark || '') + ' · 本报告由成长罗盘生成，仅供家庭内部参考。</div>'
    + '</div>';
  $('#reader').classList.remove('hidden');
  readerRepId = rep.id || null;
}

// 问诊版报告（ADR-0022）：九板块 Markdown 正文 + 免责脚注——与其他报告同壳不同芯。
// 角标 [n] 走零符号渲染里的超链接映射（证据主源），表格/标题/加粗由 md2html 统一处理。
function openConsultReader(rep) {
  const refs = {};
  (rep.evidence || []).forEach(e => {
    const u = e.links && e.links.length ? e.links[0].url : '';
    if (u) refs[e.id] = u;
  });
  const gate = rep.gate && rep.gate.status === 'blocked'
    ? '<p style="background:#fbeceb;color:#8a2b26;padding:8px 10px;border-radius:8px;font-size:13.5px">时效提示：目标年份 ' + rep.gate.target + ' 年，检索资料最新至 ' + (rep.gate.newest || '—') + ' 年，本报告未包含该年度政策。</p>' : '';
  // 正文角标 [n] 仍逐条指回原文件（refs 映射不变）；末尾清单按文件合并，见 refList。
  const ev = refList(rep.evidence);
  $('#readerBody').innerHTML = '<div class="wm">' + esc(rep.watermark || '') + '</div>'
    + '<div class="doc"><h1>' + esc(rep.title) + '</h1>'
    + '<div class="meta"><span>' + esc(rep.child_brief || '') + '</span><span>主责：' + esc(rep.agent || '') + '</span><span>生成于 ' + esc(rep.generated_at || new Date(rep.createdAt).toLocaleString('zh-CN', { hour12: false })) + '</span></div>'
    + gate
    + '<div class="md">' + md2html(rep.md_body, refs) + '</div>'
    + ev
    + '<div class="foot">' + esc(rep.disclaimer || '') + '<br>' + esc(rep.watermark || '') + ' · 本报告由成长罗盘生成，仅供家庭内部参考。</div>'
    + '</div>';
  $('#reader').classList.remove('hidden');
  readerRepId = rep.id || null;
}

$('#closeReader').onclick = () => { $('#reader').classList.add('hidden'); readerRepId = null; };
$('#printBtn').onclick = () => window.print();

/* ---------------- 输入 ---------------- */
const input = $('#input');
input.addEventListener('input', () => {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 110) + 'px';
});
input.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(input.value); }
});
$('#sendBtn').onclick = () => {
  if (S.streaming) {
    if (curCtrl) { try { curCtrl.abort(); } catch (e) {} }
    const last = S.msgs[S.msgs.length - 1];
    if (last && last.role === 'ai') {
      last.streaming = false; last.done = true; last.thinking = false;
      last.text += '\n\n> 已停止生成。';
      patchAi(last);
    }
    S.streaming = false; curCtrl = null; setBusy(false);
    saveConv();
    toast('已停止生成');
    return;
  }
  send(input.value);
};

/* ---------------- 启动 ---------------- */
boot().then(() => {
  // 服务重启后这一页自己刷新（4 秒一拍，兼作服务端「这页还开着」的心跳）
  setInterval(watchBoot, 4000);
  const params = new URLSearchParams(location.search);
  const tab = params.get('tab');
  if (tab) switchTab(tab);
  S.autoReport = params.get('report') === '1';
  const autoQ = params.get('q');
  if (autoQ) setTimeout(() => send(autoQ), 500);
});
