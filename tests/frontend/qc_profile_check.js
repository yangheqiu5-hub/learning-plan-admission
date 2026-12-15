#!/usr/bin/env node
/* 档案页冒烟检查（零依赖，node qc_profile_check.js）
 *
 * 为什么不是在浏览器里点：本机沙箱下 chrome --headless 起不来
 * （crashpad OpenProcess 拒绝访问、mojo platform_channel 拒绝访问），
 * 所以用一个最小 DOM 桩把 app.js 真实加载起来，跑真实的 renderProfile /
 * collectProfile。覆盖「渲染出哪些字段、表单怎么回填、写回什么结构」，
 * 视觉部分仍然要人工看页面。
 *
 * 改档案字段（app.js 的 GRADES / ROLES / *_OPTS / PF_SEGS 或 core/child.py 的
 * GRADE_SEQ）之后跑这个脚本，再看 qc_ask_check.py 确认链路没被带歪。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '..', '..', 'app.js'), 'utf8');

/* ---------------- 最小 DOM 桩 ---------------- */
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
  // 家庭意向多选下拉（2026-12-09 由 chips 改成下拉）：选项按钮选择器是 .ms-opt。
  // 旧选择器 .pf-chips 保留兼容，防止别处还有引用。
  if (sel.indexOf('.ms-opt') >= 0 || sel.indexOf('.pf-chips') >= 0) {
    return registry.chips;
  }
  if (sel.indexOf('data-f') >= 0) return registry.f;
  if (sel.indexOf('data-i') >= 0) return registry.i;
  return [];
};
/* 多选组桩：collectProfile 用 $('#pfSchoolType') 找到组，再 box.querySelectorAll('.opt.on')。
   真实 DOM 里是容器包着按钮；桩里给容器挂一个按选中态过滤的 querySelectorAll 即可。 */
const bindChipGroup = (id, chips) => {
  const box = q('#' + id);
  box.querySelectorAll = (s) => (s === '.opt.on' ? chips.filter(c => c.classList.contains('on')) : []);
  return box;
};

const sandbox = {
  console,
  setTimeout, clearTimeout, setInterval, clearInterval,
  URLSearchParams, AbortController, Promise, Math, Date, JSON,
  fetch: () => Promise.reject(new Error('offline（冒烟检查不打服务）')),
  location: { protocol: 'http:', search: '', href: 'http://127.0.0.1:8777/' },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  localStorage: {
    _d: {},
    getItem(k) { return k in this._d ? this._d[k] : null; },
    setItem(k, v) { this._d[k] = String(v); },
    removeItem(k) { delete this._d[k]; },
  },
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

/* 把内部符号挂到 context 上：同一段脚本里的 const 才能被后面的测试体看见 */
const EXPOSE = '\n;globalThis.__t = { S, PF_SEGS, GRADES, ROLES, SCHOOL_TYPE_OPTS, GOAL_OPTS, '
  + 'INVEST_OPTS, INTENT_MULTI, renderProfile, collectProfile, profEdit, activeChild, roleVal, '
  + 'goalText, hasOther, '
  + 'get profSec() { return profSec; }, set profSec(v) { profSec = v; } };\n';

vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src + EXPOSE, sandbox, { filename: 'app.js' });

const T = sandbox.__t;
const out = [];
const ok = (name, cond, extra) => out.push({ pass: !!cond, name, extra: extra || '' });

/* boot() 是异步的：等它把空白档案建好、离线分支走完 */
setTimeout(() => {
  const view = () => q('#view-profile').innerHTML;
  const render = (sec, edit) => {
    T.profSec = sec;
    if (edit) T.profEdit[sec] = true; else delete T.profEdit[sec];
    T.renderProfile();
    return view();
  };

  /* 1. 分段：学业成绩整段移除，顺序 basic → intent → potential */
  ok('分段只剩 基本信息/家庭意向/兴趣潜能',
    T.PF_SEGS.map(x => x.key).join(',') === 'basic,intent,potential',
    T.PF_SEGS.map(x => x.name).join(' / '));

  /* 2. 阅读态：基本信息 */
  const basic = render('basic');
  ['姓名 / 昵称', '性别', '您的身份', '就读年级', '省份', '市区', '区 / 县']
    .forEach(k => ok('基本信息含「' + k + '」', basic.indexOf('>' + k + '<') >= 0));
  ok('阅读态不再出现学业成绩', basic.indexOf('学业成绩') < 0 && basic.indexOf('语文') < 0);

  /* 3. 编辑态：基本信息的下拉 */
  const basicEdit = render('basic', true);
  ok('身份下拉是爸爸…姥爷/其他',
    ['爸爸', '妈妈', '爷爷', '奶奶', '姥姥', '姥爷', '其他']
      .every(o => basicEdit.indexOf('>' + o + '</option>') >= 0 || basicEdit.indexOf('>' + o + '</option>') >= 0));
  ok('身份下拉没有旧的「其他监护人」', basicEdit.indexOf('其他监护人') < 0);
  ok('年级下拉含幼儿园三档',
    ['幼儿园小班', '幼儿园中班', '幼儿园大班'].every(g => basicEdit.indexOf('>' + g + '</option>') >= 0));
  ok('年级下拉仍含高三', basicEdit.indexOf('>高三</option>') >= 0);
  ok('基本信息编辑态无成绩输入框', basicEdit.indexOf('data-s=') < 0);

  /* 4. 阅读态 / 编辑态：家庭意向（2026-12-03 用户口径，5 项） */
  const c = T.S.profile.children[0];
  c.intention = { schoolType: '公办', school: '中关村三小', interest: '体育类、科技类',
                  goal: '其他', goalOther: '想走科技竞赛', awards: '省级机器人一等奖', invest: '3—6 万' };
  const intent = render('intent');
  ok('阅读态显示填写的「其他」文本而不是「其他」二字',
    intent.indexOf('想走科技竞赛') >= 0 && intent.indexOf('>其他<') < 0);
  // 2026-12-09 用户需求 6：省级以上赛事奖项已删除——旧档案里的值保留在数据里但不显示
  ok('阅读态不再显示赛事奖项（需求 6）',
    intent.indexOf('省级机器人一等奖') < 0 && intent.indexOf('赛事奖项') < 0);
  ok('阅读态资金投入旧档位文案原样显示', intent.indexOf('3—6 万') >= 0);
  ok('阅读态不再展示「兴趣方向」', intent.indexOf('兴趣方向') < 0 && intent.indexOf('体育类') < 0);
  ok('阅读态 6 项标签齐全（新增目标院校层次）',
    ['升学目标期待', '目标院校层次', '目标学校', '兴趣培养主要目标', '资金投入']
      .every(t => intent.indexOf(t) >= 0));

  const intentEdit = render('intent', true);
  ok('升学目标期待是多选标签（三选）',
    T.SCHOOL_TYPE_OPTS.every(o => intentEdit.indexOf('data-iv="' + o + '"') >= 0)
    && intentEdit.indexOf('id="pfSchoolType"') >= 0
    && intentEdit.indexOf('data-k="schoolType"') >= 0);
  ok('升学目标不再是下拉单选', intentEdit.indexOf('data-i="schoolType"') < 0);
  ok('兴趣培养主要目标是多选标签（六项）',
    T.GOAL_OPTS.every(o => intentEdit.indexOf('data-iv="' + o + '"') >= 0)
    && intentEdit.indexOf('id="pfGoal"') >= 0 && intentEdit.indexOf('data-k="goal"') >= 0);
  ok('主要目标不再是下拉单选', intentEdit.indexOf('data-i="goal"') < 0);
  ok('选了「其他」才出现 goalOther 输入框', intentEdit.indexOf('data-i="goalOther"') >= 0
    && intentEdit.indexOf('想走科技竞赛') >= 0);
  ok('资金投入五档（新文案）',
    T.INVEST_OPTS.every(o => intentEdit.indexOf('>' + o + '</option>') >= 0));
  ok('旧投资档位归一化到新文案并选中（不被清掉）',
    /<option selected>3-6万<\/option>/.test(intentEdit));
  ok('已移除目标专业', intentEdit.indexOf('data-i="major"') < 0 && intent.indexOf('目标专业') < 0);
  ok('不再渲染兴趣方向多选', intentEdit.indexOf('id="pfInterest"') < 0
    && intentEdit.indexOf('暂时没有方向') < 0);

  c.intention.goal = '为特长升学做准备';
  const intentEdit2 = render('intent', true);
  ok('未选「其他」时不出现 goalOther 输入框', intentEdit2.indexOf('data-i="goalOther"') < 0);

  /* 4b. 多选串读档：多个目标按顿号切开、都点亮；「其他」有填写时读档显示填写内容 */
  c.intention.goal = '为特长升学做准备、综合能力培养';
  c.intention.schoolType = '公办、民办';
  const intentEdit3 = render('intent', true);
  ok('多选的目标都点亮',
    intentEdit3.indexOf('class="ms-opt on" data-k="goal" data-iv="为特长升学做准备"') >= 0
    && intentEdit3.indexOf('class="ms-opt on" data-k="goal" data-iv="综合能力培养"') >= 0);
  ok('多选未选的项不点亮',
    intentEdit3.indexOf('class="ms-opt on" data-k="goal" data-iv="丰富课外生活"') < 0);
  ok('阅读态多选目标用顿号连读', T.goalText(c.intention) === '为特长升学做准备、综合能力培养',
    T.goalText(c.intention));
  ok('「其他」+填写文本时读档显示填写内容',
    T.goalText({ goal: '其他', goalOther: '想走科技竞赛' }) === '想走科技竞赛');
  ok('hasOther 认多选里的「其他」', T.hasOther('为特长升学做准备、其他') === true
    && T.hasOther('综合能力培养') === false);

  /* 4c. 旧文案防丢档（2026-12-03 抓到的真坑）：旧「主要目标」第一项文案是
     「丰富课外生活，培养孩子爱好」，新口径没有这一项——不归一化的话，选过它的
     档案读档点不亮，进一次编辑态存回就被清空 */
  c.intention.goal = '丰富课外生活，培养孩子爱好';
  const intentEdit4 = render('intent', true);
  ok('旧文案「丰富课外生活，培养孩子爱好」归一化点亮新选项',
    intentEdit4.indexOf('class="ms-opt on" data-k="goal" data-iv="丰富课外生活"') >= 0,
    intentEdit4.indexOf('丰富课外生活') >= 0 ? '（有出现）' : '（没出现）');
  ok('阅读态旧文案也按新口径显示',
    T.goalText({ goal: '丰富课外生活，培养孩子爱好' }) === '丰富课外生活',
    T.goalText({ goal: '丰富课外生活，培养孩子爱好' }));

  /* 5. 写回：collectProfile 读到的结构 */
  const mk = (attr, key, val) => ({ dataset: { [attr]: key }, value: val });
  registry.f = [mk('f', 'name', '小启'), mk('f', 'gender', '女'), mk('f', 'role', '妈妈'),
                mk('f', 'grade', '幼儿园大班'), mk('f', 'province', '北京市'),
                mk('f', 'city', '北京市'), mk('f', 'district', '海淀区')];
  registry.i = [mk('i', 'school', '中关村三小'),
                mk('i', 'goalOther', '想走科技竞赛'),
                mk('i', 'awards', '省级机器人一等奖'), mk('i', 'invest', '3-6万')];
  const chipEl = (k, iv, on) => {
    const el = Object.assign(makeEl('chip'), { dataset: { k, iv } });
    if (on) el.classList.add('on');
    return el;
  };
  const schoolChips = [chipEl('schoolType', '公办', true), chipEl('schoolType', '民办', true),
                       chipEl('schoolType', '国际学校', false)];
  const goalChips = [chipEl('goal', '丰富课外生活', false), chipEl('goal', '为特长升学做准备', true),
                     chipEl('goal', '其他', true)];
  bindChipGroup('pfSchoolType', schoolChips);
  bindChipGroup('pfGoal', goalChips);
  registry.chips = schoolChips.concat(goalChips);
  absent.delete('#pfSchoolType'); absent.delete('#pfGoal');
  T.collectProfile();
  const k = T.activeChild();
  ok('写回基本信息', k.name === '小启' && k.role === '妈妈' && k.grade === '幼儿园大班' && k.district === '海淀区');
  ok('写回家庭意向（自由填写项）', k.intention.school === '中关村三小'
    && k.intention.goalOther === '想走科技竞赛' && k.intention.awards === '省级机器人一等奖'
    && k.intention.invest === '3-6万');
  ok('多选升学目标存成顿号串', k.intention.schoolType === '公办、民办', k.intention.schoolType);
  ok('多选主要目标存成顿号串（含「其他」）', k.intention.goal === '为特长升学做准备、其他',
    k.intention.goal);
  ok('兴趣方向退役后不再被写回', k.intention.interest === '体育类、科技类', k.intention.interest);
  ok('不再写 scores', !('scores' in k));

  /* 6. 多选整组收集：全部取消勾选 → 存成空串（能清掉旧值） */
  goalChips.forEach(x => x.classList.remove('on'));
  T.collectProfile();
  ok('取消全部勾选后清空该组', k.intention.goal === '', JSON.stringify(k.intention.goal));

  /* 7. 档案页不在意向段时，不能顺手把多选组清掉（组元素不在页面上） */
  c.intention.goal = '为特长升学做准备、综合能力培养';
  absent.add('#pfSchoolType'); absent.add('#pfGoal');
  registry.i = [];
  T.collectProfile();
  ok('切到别的分段不误清多选目标', k.intention.goal === '为特长升学做准备、综合能力培养',
    k.intention.goal);
  ok('切到别的分段不误清兴趣方向', k.intention.interest === '体育类、科技类', k.intention.interest);
  absent.delete('#pfSchoolType'); absent.delete('#pfGoal');

  /* 8. 老档案的身份值不在新选项里，按未填处理 */
  ok('旧的「家长 / 其他监护人」当未填', T.roleVal({ role: '家长' }) === '' && T.roleVal({ role: '妈妈' }) === '妈妈',
    JSON.stringify([T.roleVal({ role: '家长' }), T.roleVal({ role: '妈妈' })]));

  /* ---------------- 输出 ---------------- */
  const bad = out.filter(x => !x.pass);
  out.forEach(x => console.log((x.pass ? '  ok   ' : '  FAIL ') + x.name + (x.pass || !x.extra ? '' : '  → ' + x.extra)));
  console.log('\n' + (out.length - bad.length) + '/' + out.length + ' 通过');
  process.exit(bad.length ? 1 : 0);
}, 80);
