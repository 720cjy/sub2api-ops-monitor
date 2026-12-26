const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

test('the home page opens today’s request logs and still switches tabs and date ranges', async () => {
  // Just after midnight in Shanghai, where the UTC date is still yesterday.
  process.env.TZ = 'Asia/Shanghai';
  let now = Date.parse('2026-12-09T00:17:32+08:00');
  class Clock extends Date {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return now; }
  }
  const html = readFileSync(join(__dirname, 'index.html'), 'utf8');
  const select = html.match(/<select\b[^>]*id="timeline-select"[^>]*>([\s\S]*?)<\/select>/)[0];
  const options = [...select.matchAll(/<option\b[^>]*value="([^"]+)"[^>]*>/g)];
  const selected = (options.find(([tag]) => /\bselected\b/.test(tag)) || options[0])[1];
  assert.equal(selected, 'today');

  function element(tag = '') {
    const classes = new Set((tag.match(/class="([^"]+)"/)?.[1] || '').split(/\s+/));
    return {classList:{add:key => classes.add(key), remove:key => classes.delete(key),
      contains:key => classes.has(key), toggle:(key, on) => on ? classes.add(key) : classes.delete(key)},
      addEventListener() {}, setAttribute(name, value) { this[name] = String(value); },
      replaceChildren() { this.innerHTML = ''; }};
  }
  const tabs = [...html.matchAll(/<button\b[^>]*data-tab="([^"]+)"[^>]*>/g)]
    .map(([tag, tab]) => ({...element(tag), dataset:{tab}}));
  const panels = new Map([...html.matchAll(/<section\b[^>]*id="([^"]+)"[^>]*>/g)]
    .filter(([tag]) => element(tag).classList.contains('panel')).map(([tag, id]) => [id, element(tag)]));
  const elements = new Map(panels);
  const get = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  get('timeline-select').value = selected;
  function assertTab(id) {
    assert.deepEqual(tabs.filter(b => b.classList.contains('active')).map(b => b.dataset.tab), [id]);
    assert.deepEqual([...panels.keys()].filter(key => !panels.get(key).classList.contains('hidden')), [id]);
  }
  assertTab('logs');
  assert.deepEqual(tabs.map(b => b.dataset.tab), ['upstream','request','logs','rotation-board','journal','rests']);
  assert.doesNotMatch(html, /本页请求成功率|success-rate/);
  assert.match(html, /<details class="legacy-records">/);

  const urls = [];
  let finishToday;
  const todayResponse = new Promise(resolve => { finishToday = resolve; });
  const logs = model => ({total:5000000,source:'logs',rows:[{status:'success', model, created_at:new Date(now-1000).toISOString()}]});
  const events = [];
  const context = vm.createContext({Date:Clock, Event, setTimeout() {},
    document:{getElementById:get, querySelector:() => null, dispatchEvent:e => events.push(e.type),
      querySelectorAll:selector => selector === '.tab' ? tabs : selector === '.panel' ? [...panels.values()] : []},
    fetch:async url => {
      urls.push(url);
      const snapshot = !url.startsWith('/api/request-logs') ? {} : urls.length === 1 ? todayResponse : logs('six-hour-result');
      return {ok:true, json:async () => snapshot};
    }
  });
  vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
  await new Promise(setImmediate);
  assert.equal(urls[0], '/api/request-logs?start='+Date.parse('2026-12-09T00:00:00+08:00')+'&end='+now+'&page=1&coverage=retained');
  assertTab('logs');

  // Include the first and last bins, skip invalid timestamps and out-of-range records.
  context.samples = ['2026-12-09T00:00:00+08:00', '2026-12-08T23:59:59+08:00',
    'not a timestamp', new Date(now).toISOString(), new Date(now).toISOString(),
    new Date(now+1).toISOString()].map(created_at => ({created_at}));
  vm.runInContext("renderErrorTrend('request-trend', samples)", context);
  const chart = get('request-trend');
  assert.match(chart.innerHTML, /单段最高 2 次/);
  assert.match(chart.innerHTML, /<polyline points="0,16 .*150,3"/);
  vm.runInContext("renderErrorTrend('request-trend', samples.slice(1,3))", context);
  assert.equal(chart.innerHTML, '');

  tabs.find(b => b.dataset.tab === 'rotation-board').onclick();
  assertTab('rotation-board');
  assert.doesNotMatch(html, /api\/rotation\/(settings|toggle)/);
  assert.doesNotMatch(html, /并发与优先级|并发和优先级|window-rules/);
  vm.runInContext("renderTuningStatus({enabled:true, waiting:'等待完整采样'})", context);
  assert.match(get('rotation').textContent, /等待完整采样/);
  assert.match(html, /首字自动调档[\s\S]*TPS 调档与静置[\s\S]*10 分钟[\s\S]*503 静置移组[\s\S]*72 小时/);
  get('timeline-select').value = '6';
  const onChange = select.match(/onchange="([^"]+)"/)[1];
  vm.runInContext('(function(){'+onChange+'}).call(document.getElementById("timeline-select"))', context);
  await new Promise(setImmediate);
  assert.ok(urls.includes('/api/status?logs=paged&start='+(now-6*3600000)+'&end='+now));
  assert.equal(vm.runInContext('statusQuery(false)', context),
    '/api/status?logs=paged&start='+(now-1800000)+'&end='+now+'&model_start='+(now-6*3600000)+'&model_end='+now);
  assert.match(get('logs-body').innerHTML, /six-hour-result/);
  finishToday(logs('late-today-result'));
  await new Promise(setImmediate);
  assert.equal(get('timeline-select').value, '6');
  assertTab('rotation-board');
  assert.match(get('logs-body').innerHTML, /six-hour-result/);
  assert.doesNotMatch(get('logs-body').innerHTML, /late-today-result/);
  await vm.runInContext('readLogPage(250000)', context);
  assert.match(urls.at(-1), /&page=250000$/);
  assert.match(get('logs-page-info').textContent, /250000 \/ 250000/);

  // An older background poll must not replace an operator's newer refresh.
  let finishPoll;
  const delayed = new Promise(resolve => { finishPoll = resolve; });
  let logData = logs('current');
  let statusRequests = 0;
  const refreshed = {
    model_stats:{history:'ok', requests:2, rows:[{model:'fresh', channel:'codex', requests:2, successes:2, failures:0}]},
    ready:true, account_stats:{scheduling_on:2,total:5,scheduling_unknown:1,
      priorities:[{priority:0,count:1},{priority:null,count:1}]},
    sources:{accounts:{state:'error',updated_at:new Date(now).toISOString()}, logs:{state:'error'}}
  };
  context.document.querySelector = selector => selector.startsWith('meta') ? {content:'fixture'} : null;
  context.fetch = async url => {
    if (url.startsWith('/api/request-logs')) return {ok:true, json:async () => logData};
    statusRequests++;
    if (url.startsWith('/api/status')) return {ok:true, json:() => delayed};
    return {ok:true, json:async () => refreshed};
  };
  const slow = vm.runInContext('loadData()', context);
  const manual = vm.runInContext('manualRefresh()', context);
  await vm.runInContext('loadData()', context);
  await manual;
  finishPoll({ready:true, model_stats:{rows:[]}, account_stats:{scheduling_on:0,total:0}});
  await slow;
  assert.equal(statusRequests, 2);
  assert.match(get('model-body').innerHTML, /fresh.*codex/);
  assert.equal(get('production-count').textContent, '2 / 5');
  assert.match(get('production-note').textContent, /状态未知 1 个.*账号清单沿用缓存/);
  const priorityRows = () => [...get('priorities').innerHTML.matchAll(/<span>(.*?)<\/span>/g)]
    .map(([, row]) => row.replace(/<\/?b>/g, ''));
  assert.deepEqual(priorityRows(), ['优先级未知：1 个号']);
  assert.match(get('production-note').textContent, /其中 1 个未列入分布/);
  const priorities = get('priorities').innerHTML;
  logData = {...logData, source:'request'};
  await vm.runInContext('readLogPage(1)', context);
  vm.runInContext('render()', context);
  assert.equal(get('priorities').innerHTML, priorities);
  assert.match(get('logs-page-info').textContent, /仅请求错误/);
  const logRow = (before, after, extra = {}) => {
    context.row = {kind:'adjust', account_name:'<script>',account_id:'21',
      previous:{priority:before,concurrency:6}, target:{priority:after,concurrency:2}, ...extra};
    return vm.runInContext('journalRow(row)', context);
  };
  vm.runInContext("renderTuningStatus({enabled:true, policy:'ttft_503'})", context);
  assert.equal(get('tuning-toggle').disabled, true);
  assert.match(html, /同一次上游尝试返回 503，且报错文案为/);
  assert.ok(html.includes('<strong id="breaker-message">Our servers are currently overloaded. Please try again later.</strong>'));
  assert.ok(html.includes("$('breaker-message').textContent"));
  assert.match(html, /可能同时静置多个账号，并发不变/);
  assert.doesNotMatch(html, /移组 1 小时|24 小时内再报|最多静置一个/);
  assert.doesNotMatch(html, /选择试点账号|核验移组恢复|缩回单账号|纳入下一批/);
  const policy = {enabled:true,policy:'ttft_503',running:false,can_control:true,
    group_id:19,version:0,key_ref:'writer',all_group:true,can_follow:true,members:[],rules:{ttft:true,breaker:true}};
  context.policy = policy;
  context.roster = Array.from({length:46}, (_,i) => 11+i);
  context.confirm = () => assert.fail('automatic tuning must not open a dialog');
  const posts = [];
  context.capture = (action, body) => posts.push([action, JSON.parse(JSON.stringify(body))]);
  const toggle = get('tuning-toggle');
  assert.match(html, /id="tuning-toggle" role="switch" aria-label="自动调参总开关"/);
  assert.match(readFileSync(join(__dirname,'accounts.html'),'utf8'), /href="\/#tuning">自动调参总开关/);
  vm.runInContext("renderTuningStatus({enabled:false,readonly:'本实例只读',control_url:'https://ops.example.org/#tuning'})",context);
  assert.equal(toggle.disabled,true);
  assert.equal(toggle['aria-checked'],'false');
  assert.match(get('rotation').textContent,/本实例只读/);
  assert.equal(get('tuning-link').href,'https://ops.example.org/#tuning');
  assert.equal(get('tuning-link').hidden,false);
  vm.runInContext("renderTuningStatus({enabled:false,control_url:'javascript:alert(1)'})",context);
  assert.equal(get('tuning-link').hidden,true);
  vm.runInContext('renderTuningStatus({...policy,can_control:false,running:true,master_on:true,active:true,member_count:1})',context);
  assert.equal(toggle.disabled,true);
  assert.equal(toggle['aria-checked'],'true');
  vm.runInContext('renderTuningStatus({...policy,can_control:false,member_count:1})',context);
  assert.equal(get('tuning-state').textContent,'已暂停');
  assert.equal(toggle.disabled,true);
  vm.runInContext('renderTuningStatus({enabled:true,can_control:false,running:false,master_paused:true,member_count:0})',context);
  assert.equal(get('tuning-state').textContent,'已暂停');
  assert.equal(toggle.disabled,true);
  vm.runInContext('renderTuningStatus({...policy,running:true,active:false,master_on:true,member_count:1,members:[21]})',context);
  assert.equal(get('tuning-state').textContent,'未生效');
  assert.equal(toggle.disabled,false);
  assert.equal(toggle['aria-checked'],'true');
  vm.runInContext("renderTuningStatus({...policy,running:true,active:false,master_on:false,waiting:'调参任务待命，自动写入已暂停'})",context);
  assert.equal(toggle['aria-checked'],'false');
  assert.doesNotMatch(get('rotation').textContent,/已暂停/);
  assert.equal(toggle.disabled,false);
  vm.runInContext('state.tuning=policy; renderTuningStatus(policy); globalThis.originalPost=postTuning; postTuning=capture', context);
  assert.equal(get('scope-preview').disabled, false);
  assert.match(get('rotation').textContent, /尚未开启.*总开关核对名单.*确认后才会开启/);
  assert.equal(toggle.disabled, false);
  toggle.onclick();
  assert.deepEqual(posts.pop(), ['preview',{group_id:19,version:0,key_ref:'writer',explain:true}]);
  vm.runInContext('scopePreview={...scopeFields(policy),eligible:roster,excluded:[77]}; renderTuningStatus(policy)',context);
  assert.equal(toggle['aria-checked'],'false');
  assert.equal(toggle.disabled,true);
  get('scope-cancel').onclick();
  assert.equal(get('scope-options').hidden,true);
  assert.equal(posts.length,0);
  vm.runInContext('scopePreview={...scopeFields(policy),eligible:roster,excluded:[77]}; renderTuningStatus(policy)',context);
  assert.equal(get('scope-options').hidden, false);
  assert.match(get('scope-excluded').textContent, /排除 1 个.*#77/);
  assert.match(get('scope-eligible').textContent, /符合条件 46 个.*#56/);
  assert.match(get('scope-start').textContent,/新增投产账号自动加入/);
  get('rule-breaker').checked=false;
  get('rule-breaker').onchange();
  vm.runInContext('renderTuningStatus(policy)',context);
  assert.equal(get('rule-breaker').checked, false);
  assert.equal(get('rule-tps').checked, true);
  assert.match(vm.runInContext('ruleNotice(ruleDraft.rules)',context),/4 档.*10 分钟.*回组权限/);
  get('scope-start').onclick();
  assert.deepEqual(posts.pop(), ['start',{group_id:19,version:0,key_ref:'writer',members:context.roster,
    rules:{ttft:true,tps:true,breaker:false},auto_enroll:true}]);
  vm.runInContext('state.tuning={...policy,version:1,members:roster,member_count:46,running:true,active:true,confirmed_at:2}; renderTuningStatus(state.tuning)',context);
  assert.equal(toggle['aria-checked'],'true');
  assert.equal(get('scope-options').hidden, true);
  assert.equal(get('scope-preview').disabled, true);
  assert.equal(get('tuning-group').textContent,'分组 19');
  assert.equal(get('tuning-included').textContent,'46');
  assert.equal(get('rotation').textContent,'');
  assert.equal(get('scope-saved').hidden,true);
  get('scope-count').onclick();
  assert.equal(get('scope-saved').hidden,false);
  assert.match(get('scope-info').textContent,/46 个账号.*授权标识 writer/);
  assert.match(get('rule-notice').textContent,/首字自动调档开.*TPS 调档与静置关.*503 静置移组开/);
  vm.runInContext('Object.assign(state.tuning,{auto_enroll:true,roster:{checked:Date.now()/1000,operating:47,excluded:1},last_evaluated_at:new Date().toISOString()});renderTuningStatus(state.tuning)',context);
  assert.equal(get('tuning-operating').textContent,'47');
  assert.equal(get('tuning-excluded').textContent,'1');
  assert.equal(get('tuning-excluded')['data-alert'],'true');
  assert.equal(get('roster-time').textContent,'00:17:32');
  assert.equal(get('evaluation-time').textContent,'00:17:32');
  assert.equal(get('scope-saved').hidden,false);
  assert.doesNotMatch(html,/id="rule-save"/);
  assert.equal(get('rule-tps').checked,false);
  get('rule-tps').checked=true;
  get('rule-tps').onchange();
  assert.deepEqual(posts.pop(), ['rules',{group_id:19,version:1,key_ref:'writer',members:context.roster,
    rules:{ttft:true,tps:true,breaker:true}}]);
  vm.runInContext('state.tuning.rules={ttft:true,tps:true,breaker:true};renderTuningStatus(state.tuning)',context);
  get('rule-ttft').checked=false;
  get('rule-ttft').onchange();
  assert.deepEqual(posts.pop(), ['rules',{group_id:19,version:1,key_ref:'writer',members:context.roster,
    rules:{ttft:false,tps:true,breaker:true}}]);
  vm.runInContext("state.tuning.resting_count=2;renderTuningStatus(state.tuning)",context);
  assert.match(get('rotation').textContent,/2 个账号静置中.*到期回组/);
  const recoveryOnly = get('recovery-only');
  assert.equal(recoveryOnly.disabled, false);
  recoveryOnly.onclick();
  assert.deepEqual(posts.pop(), ['rules',{group_id:19,version:1,key_ref:'writer',members:context.roster,
    rules:{ttft:false,tps:false,breaker:false}}]);
  vm.runInContext('renderTuningStatus({...state.tuning,rules:{ttft:false,tps:false,breaker:false}})',context);
  assert.equal(get('tuning-state').textContent,'仅恢复');
  assert.equal(recoveryOnly.hidden,true);
  recoveryOnly.onclick();
  vm.runInContext('renderTuningStatus({...state.tuning,can_control:false})',context);
  assert.equal(recoveryOnly.hidden,true);
  recoveryOnly.onclick();
  vm.runInContext('renderTuningStatus(state.tuning)',context);
  assert.equal(posts.length,0);
  assert.equal(toggle['aria-checked'],'true');
  toggle.onclick();
  assert.deepEqual(posts.pop(), ['control',{version:1,running:false}]);
  vm.runInContext('state.tuning={...state.tuning,master_on:false,running:false,active:false,version:2};renderTuningStatus(state.tuning)',context);
  assert.equal(toggle['aria-checked'],'false');
  assert.equal(get('tuning-state').textContent,'已暂停');
  assert.equal(toggle.disabled,false);
  toggle.onclick();
  assert.deepEqual(posts.pop(),['control',{version:2,running:true,members:context.roster}]);
  assert.equal(toggle['aria-checked'],'false');
  vm.runInContext('state.tuning.unconfirmed=true;renderTuningStatus(state.tuning)',context);
  assert.equal(toggle.disabled,true);
  toggle.onclick();
  assert.equal(posts.length,0);
  vm.runInContext('state.tuning.unconfirmed=false;renderTuningStatus(state.tuning)',context);
  get('rule-tps').checked=false;
  get('rule-tps').onchange();
  assert.deepEqual(posts.pop(), ['rules',{group_id:19,version:2,key_ref:'writer',members:context.roster,
    rules:{ttft:true,tps:false,breaker:true}}]);
  assert.equal(toggle['aria-checked'],'false');
  vm.runInContext('state.tuning={...state.tuning,version:3,auto_enroll:true,members:[],member_count:0}; renderTuningStatus(state.tuning)',context);
  toggle.onclick();
  assert.deepEqual(posts.pop(),['control',{version:3,running:true,members:[]}]);
  vm.runInContext('controlBusy=true;renderTuningStatus(state.tuning)',context);
  toggle.onclick();
  get('rule-ttft').onchange();
  assert.equal(posts.length,0);
  vm.runInContext('controlBusy=false',context);
  vm.runInContext('postTuning=originalPost; state.tuning=undefined; renderTuningStatus({enabled:true})',context);
  assert.equal(get('rule-switches').hidden, true);
  assert.equal(get('scope-members').textContent, '');
  assert.equal(get('scope-saved').hidden,true);
  assert.equal(get('scope-info').textContent,'');
  assert.match(logRow(4,4,{kind:'scope',action:'rules',group:19,rules:policy.rules}),/修改策略开关.*503 静置移组开/);
  const groupLog = {kind:'scope',action:'rules',at:123,group:19,rules:policy.rules,actor:'operator'};
  const members = Array.from({length:46}, (_, i) => i+101);
  const folded = logRow(4,4,{...groupLog,members});
  assert.match(folded,/503 静置移组开.*<details class="journal-members"[^>]*><summary>46 个账号<\/summary><small>#101、#102.*#146<\/small><\/details><small>operator<\/small>/);
  assert.doesNotMatch(folded, /<details[^>]*\bopen\b/);
  assert.doesNotMatch(logRow(4,4,groupLog), /<details|#101/);
  assert.doesNotMatch(logRow(4,4,{...groupLog,members:[]}), /<details|0 个账号/);
  assert.match(logRow(4,4,{...groupLog,kind:'start',members:['<img>']}), /全量开启.*<summary>1 个账号<\/summary>.*#&lt;img&gt;/);
  assert.match(logRow(4,4,{kind:'scope',action:'sync',group:19,count:46,added:members,removed:[2,3]}),
    /<summary>新增 46 个账号<\/summary>.*<summary>退出调参 2 个账号<\/summary>/);
  assert.match(logRow(4,4,{kind:'scope',count:46}), /保存名单.*46 个账号/);
  assert.match(logRow(4,4,{kind:'scope',count:2,members:[11,12]}), /保存名单.*#11、#12/);
  assert.match(logRow(4,4,{kind:'scope',action:'sync',group:19,count:45,added:[77],removed:[12]}),
    /自动同步投产名单.*当前 45 个.*新增 #77.*退出调参 #12/);
  assert.match(logRow(4, 4, {kind:'policy', action:'remove', reason:'<alert>', rest_until:1}),
    /移组静置.*&lt;alert&gt;.*到期/);
  assert.match(logRow(4, 4, {kind:'policy', action:'return', reason:'已恢复'}), /恢复原分组/);
  for (const [row, label] of [
    [{kind:'retire_group', group:20}, '退役调参分组'],
    [{kind:'missing_account', account_id:'21'}, '账号删除结案'],
    [{kind:'manual_rest', action:'restored', account_id:'21'}, '定时停调恢复']
  ]) {
    context.row = {...row, actor:'<operator>'};
    const rendered = vm.runInContext('journalRow(row)', context);
    assert.ok(rendered.includes(label));
    assert.ok(rendered.includes('&lt;operator&gt;'));
  }
  vm.runInContext("renderTuningStatus({enabled:true})", context);
  assert.equal(get('tuning-toggle').disabled, true);
  assert.match(logRow(6, 2), /&lt;script&gt;.*优先级升级.*6 → 2.*待核对/);
  const priority = vm.runInContext('journalRow(row, true)', context);
  assert.match(html, /value="all" selected>全部调参记录/);
  assert.match(html, /value="membership">移组与恢复/);
  assert.match(html, /静置与恢复 · TPS 低速 \/ 503 过载/);
  context.activeRest = {account_id:'21',account_name:'<test>',group:19,
    started_at:now/1000,until:now/1000+72*3600,phase:'resting',return_ref:'a'.repeat(24)};
  const renderRest = () => vm.runInContext('restRow(activeRest,Date.now()/1000,false)',context);
  assert.doesNotMatch(renderRest(),/解除静置/);
  vm.runInContext('state.tuning={can_control:true}',context);
  assert.match(renderRest(),/&lt;test&gt;.*剩余 72 小时 0 分.*计划恢复 2026-12-12 00:17:32.*解除静置/);
  const blockedRest = {...context.activeRest, until:now/1000-1, blocked_reason:'<group>',checked_at:now/1000};
  context.blockedRest = blockedRest;
  assert.match(vm.runInContext('restRow(blockedRest,Date.now()/1000,false)',context),
    /已到期.*&lt;group&gt;.*最近核对 2026-12-09 00:17:32/);
  assert.match(vm.runInContext('recoveryRow({...blockedRest,kept_disabled:true})',context), /回组时接单保持关闭/);
  context.activeRest.rest_kind = 'tps_slow_10m';
  context.activeRest.until = now/1000+600;
  assert.match(renderRest(),/TPS 低速 · 10 分钟.*剩余 10 分.*计划恢复 2026-12-09 00:27:32.*解除静置/);
  assert.doesNotMatch(renderRest(),/503|72 小时/);
  assert.match(logRow(4,4,{kind:'policy',action:'remove',rest_kind:'tps_slow_10m',reason:'低速 3/10',sample_at:now/1000}),
    /TPS 低速.*移组静置.*低速 3\/10.*采样截至 2026-12-09 00:17:32/);
  const restored = {...context.activeRest, manual:true, actor:'<operator>',rest_started_at:now/1000,
    scheduled_return:now/1000+600, verified_at:now/1000+36,original_group:19};
  context.externalRest = {...restored, manual:false, external:true};
  assert.match(vm.runInContext('recoveryRow(externalRest)', context), /主站已回组 · 回读确认.*&lt;operator&gt;/);
  vm.runInContext('showRests({now:activeRest.until+1, rests:[activeRest], paused:true})',context);
  assert.match(get('rest-summary').textContent, /到期未确认 1 个.*全局暂停/);
  const previousFetch = context.fetch;
  context.fetch = async url => {
    assert.equal(url, '/api/tuning/logs?page=1&kind=rest');
    return {ok:true,json:async()=>({page:1,total:1,rows:[restored],rests:[context.activeRest],now:now/1000})};
  };
  tabs.find(b=>b.dataset.tab==='rests').onclick();
  await new Promise(setImmediate);
  assertTab('rests');
  const button = id => ({dataset:{returnId:id,returnRef:id.repeat(12),returnGroup:'19'}});
  const left = button('21'), right = button('22');
  const clickReturn = button => get('rest-list').onclick({target:{closest:()=>button}});
  await clickReturn(left);
  assert.equal(left.textContent, '确认回组');
  await clickReturn(right);
  assert.equal(left.textContent, '解除静置');
  assert.equal(right.textContent, '确认回组');
  await get('rests-refresh').onclick();
  assert.equal(right.textContent, '解除静置');
  assert.equal(get('return-note').textContent, '');
  assert.match(get('rest-list').innerHTML, /开始静置 2026-12-09 00:17:32.*计划恢复 2026-12-09 00:27:32.*解除静置/);
  assert.match(get('rests-body').innerHTML, /&lt;test&gt;.*原分组 19.*TPS 低速.*00:17:32.*00:27:32.*00:18:08.*手动恢复.*&lt;operator&gt;/);
  assert.doesNotMatch(get('rests-body').innerHTML, /<operator>|data-return/);
  assert.match(vm.runInContext('recoveryRow({kind:"hidden"})',context),/账号当前不可见/);
  assert.match(vm.runInContext('recoveryRow({rest_kind:"503_exact_overload"})',context),/503 过载.*自动恢复/);
  tabs.find(b=>b.dataset.tab==='logs').onclick();
  context.fetch = previousFetch;
  context.activeRest.phase = 'returning';
  assert.doesNotMatch(renderRest(),/解除静置/);
  assert.match(renderRest(),/回组待核对/);
  assert.match(logRow(2,2,{kind:'policy',action:'return',manual:true,actor:'<x>',verified_at:now/1000}),
    /手动恢复原分组.*&lt;x&gt;.*已恢复.*2026-12-09 00:17:32/);
  assert.match(priority, /优先级升级.*6 → 2/);
  assert.equal(priority.match(/<td[ >]/g).length, 6);
  assert.doesNotMatch(priority, /并发|<script>/);
  assert.match(logRow(1, 3, {verified_at:1}), /优先级降级.*回读确认/);
  assert.match(logRow(2, 2), /降并发.*2（不变）/);
  assert.doesNotMatch(logRow(2, 2), /优先级降级/);
  assert.match(logRow(3, 2, {kind:'restore'}), /回滚 · 优先级升级/);
  assert.match(logRow(3, 2, {reviewed_at:1}), /未确认写入.*人工已结案/);
  assert.match(logRow(3, 2, {verified_at:1,review_reason:'观察超时'}), /回读确认.*观察超时/);
  assert.match(html, /优先级分布 · 已开启调度/);
  vm.runInContext('renderProductionAccounts({scheduling_on:18,total:55,priorities:[{priority:1,count:12},{priority:2,count:6}]})', context);
  assert.equal(get('production-count').textContent, '18 / 55');
  assert.deepEqual(priorityRows(), ['优先级1：12 个号', '优先级2：6 个号']);
  assert.doesNotMatch(get('production-note').textContent, /未列入分布/);
  vm.runInContext('renderProductionAccounts({scheduling_on:8,total:12,priorities:[{priority:0,count:5},{priority:1,count:3}]})', context);
  assert.deepEqual(priorityRows(), ['优先级1：3 个号']);
  assert.equal(get('production-count').textContent, '8 / 12');
  assert.match(get('production-note').textContent, /其中 5 个未列入分布/);
  vm.runInContext('renderProductionAccounts({scheduling_on:5,total:5,priorities:[{priority:0,count:5}]})', context);
  assert.equal(get('priorities').innerHTML, '暂无可展示的优先级');
  assert.equal(get('production-count').textContent, '5 / 5');
  vm.runInContext('renderProductionAccounts({priorities:[{priority:2,count:3}]})', context);
  assert.deepEqual(priorityRows(), ['优先级1：0 个号', '优先级2：3 个号']);
  vm.runInContext('renderProductionAccounts({scheduling_on:0,total:55,priorities:[]})', context);
  assert.equal(get('priorities').innerHTML, '暂无开启调度的账号');
  assert.equal(get('production-count').textContent, '0 / 55');
  vm.runInContext('renderProductionAccounts({priorities:Array.from({length:10},(_,priority)=>({priority,count:2}))})',context);
  assert.match(get('priorities').innerHTML, /优先级4：.*<details>.*其余 5 档.*优先级9：/);
  assert.doesNotMatch(get('priorities').innerHTML, /优先级0：/);
  assert.equal(get('tuning-toggle').disabled,true);
  let finishPage;
  const pendingPage = new Promise(resolve => { finishPage = resolve; });
  context.fetch = async url => url.startsWith('/api/request-logs')
    ? {ok:true, json:() => pendingPage} : {ok:false, status:403};
  assert.match(get('logs-body').innerHTML, /current/);
  vm.runInContext("renderErrorTrend('request-trend', samples)", context);
  assert.match(chart.innerHTML, /<polyline/);
  const oldPage = vm.runInContext('readLogPage(2)', context);
  await vm.runInContext('loadData()', context);
  finishPage(logs('expired-session-log'));
  await oldPage;
  assert.match(get('errors').innerHTML, /重新登录/);
  assert.equal(get('production-count').textContent, '—');
  assert.equal(get('priorities').innerHTML, '—');
  assert.equal(get('logs-body').innerHTML, '');
  assert.equal(get('model-body').innerHTML, '');
  assert.equal(get('model-count').innerHTML, '');
  assert.equal(get('model-table').hidden, true);
  assert.equal(get('rests-body').innerHTML, '');
  assert.equal(get('rest-list').innerHTML, '');
  assert.equal(chart.innerHTML, '');
  assert.deepEqual(events, ['ops-access-expired']);

  // A control denial invalidates a status poll already in flight.
  let finishStatus;
  context.fetch = async url => url.startsWith('/api/status')
    ? {ok:true,json:()=>new Promise(resolve=>{finishStatus=resolve;})} : {ok:true,json:()=>logs('test')};
  const oldStatus = vm.runInContext('loadData()',context);
  await new Promise(setImmediate);
  vm.runInContext('state.tuning=policy; opsPost=async()=>({status:403})',context);
  await vm.runInContext('postTuning("preview",scopeFields(policy),policy)',context);
  finishStatus({tuning:policy});
  await oldStatus;
  assert.equal(get('tuning-toggle').disabled,true);
  assert.equal(vm.runInContext('state.tuning',context), undefined);
  assert.deepEqual(events,['ops-access-expired','ops-access-expired']);

  // Manual refresh and log pagination can each be the first request to observe a lost login.
  for (const trigger of ['manualRefresh()', 'readLogPage(1)']) {
    context.snapshot = refreshed;
    vm.runInContext('state = snapshot; render()', context);
    assert.match(get('model-body').innerHTML, /fresh/);
    context.fetch = async url => url.startsWith('/api/request-logs') && trigger === 'manualRefresh()'
      ? {ok:true, json:async () => logs('current')} : {ok:false, status:401};
    vm.runInContext('opsPost=async()=>({type:"opaqueredirect"})', context);
    await vm.runInContext(trigger, context);
    assert.equal(get('model-body').innerHTML, '');
    assert.equal(get('model-table').hidden, true);
    assert.match(get('model-empty').textContent, /重新登录/);
  }

  context.URL = URL;
  context.location = {href:'https://test.invalid/?tuning_group=20'};
  vm.runInContext("state.tuning={...policy,group_id:20,group_options:[{id:19,label:'A'},{id:20,label:'B'}]}; renderTuningStatus(state.tuning)", context);
  assert.equal(get('accounts-nav').href,'/accounts?tuning_group=20');
  assert.equal(vm.runInContext('multipleTuningGroups()', context),true);
  vm.runInContext('showRests({paused:true,rests:[]})',context);
  assert.match(get('rest-summary').textContent,/分组 #20 已暂停/);
  assert.doesNotMatch(get('rest-summary').textContent,/全局暂停/);
  assert.match(logRow(1,1,{kind:'pause',profile_group:20}),/分组 #20/);
  vm.runInContext("renderTuningStatus({...policy,group_configuration_error:'额外调参分组配置有误'})",context);
  assert.match(get('rotation').textContent, /额外调参分组配置有误/);
  assert.equal(get('rotation')['data-warning'],'true');

  for (const value of [null,undefined,'','  ',false,true,-1,'-20']) {
    context.missing=value;
    assert.equal(vm.runInContext('duration(missing)',context),'—');
    assert.equal(vm.runInContext('durationClass(missing)',context),'muted');
  }
  assert.equal(vm.runInContext('duration(0)',context),'0 ms');
  assert.equal(vm.runInContext('durationClass(0)',context),'good');
  context.fetch=async url=>{urls.push(url);return {ok:true,json:async()=>({history:{state:'ok'}})};};
  vm.runInContext("timelineHours='yesterday';needsFullLoad=true;state={};",context);
  await vm.runInContext('loadData()',context);
  urls.length=0;
  now+=24*3600000;
  await vm.runInContext('loadData()',context);
  const statusURL=urls.find(url=>url.startsWith('/api/status'));
  assert.equal(new URLSearchParams(statusURL.split('?')[1]).get('start'),String(new Clock().setHours(0,0,0,0)-86400000));
  assert.ok(!statusURL.includes('model_start'));
  urls.length=0;
  now+=1000;
  await vm.runInContext('loadData()',context);
  assert.ok(urls.find(url=>url.startsWith('/api/status')).includes('model_start'));
  urls.length=0;
  now+=31*60000;
  await vm.runInContext('loadData()',context);
  assert.ok(!urls.find(url=>url.startsWith('/api/status')).includes('model_start'));
});

test('the model table escapes labels and separates missing samples, rates and incomplete coverage', () => {
  const html = readFileSync(join(__dirname, 'index.html'), 'utf8');
  assert.match(html, /id="tuning"[\s\S]*?<details id="model-stats" open>[\s\S]*?<section class="stats">/);
  const elements = {};
  const context = vm.createContext({document:{getElementById:id=>elements[id] ??= {}}});
  const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  vm.runInContext(script.slice(script.indexOf('let state={}'),script.indexOf('function rotationTime('))+
    script.slice(script.indexOf('function renderModelStats('), script.indexOf('function renderProductionAccounts(')),context);
  const row = {model:'<img src=x>',channel:'<script>',requests:100,successes:99,failures:1,
    first_samples:0,avg_first_ms:null,duration_samples:78,avg_duration_ms:1234.6};
  context.report = {requests:10102,history:'partial',combined:true,retained_after:100,rows:[
    row,{...row,successes:2,failures:98,requests:100},{...row,successes:9901,requests:9902}]};
  vm.runInContext('renderModelStats(report)', context);
  const rows = elements['model-body'].innerHTML;
  assert.match(rows, /&lt;img src=x&gt;.*&lt;script&gt;/);
  assert.doesNotMatch(rows, /<img|<script|NaN|100\.0%/);
  assert.match(rows, /rate caution">99\.0%/);
  assert.match(rows, /rate low">2\.0%/);
  assert.match(rows, /&gt;99\.9%/);
  assert.match(rows, /—<\/td><td title="78 条有效样本">1235 ms/);
  assert.match(elements['model-note'].textContent, /不完整.*仅保留.*合并/);
  vm.runInContext('renderModelStats({rows:[],history:"ok"})', context);
  assert.equal(elements['model-note'].textContent, '');
  assert.equal(elements['model-body'].innerHTML, '');
  assert.match(elements['model-empty'].textContent, /暂无/);
  vm.runInContext('renderModelStats({error:"请求日志已过期"})', context);
  assert.match(elements['model-empty'].textContent, /过期/);
  assert.equal(elements['model-table'].hidden,true);
});

test('all three pages share a keyboard-accessible theme toggle, even with storage blocked', () => {
  for (const page of ['index.html','accounts.html','usage.html']) {
    const html = readFileSync(join(__dirname, page), 'utf8');
    assert.match(html, /<button [^>]*class="hub-theme-toggle"[^>]*aria-pressed="false"/);
    assert.match(html, /<script src="\/monitor-shell.js"><\/script>/);
    const nav = html.match(/<nav aria-label="监控模式">([\s\S]*?)<\/nav>/)[1];
    const paths = ['/accounts', '/', '/usage', '/manage'];
    assert.deepEqual([...nav.matchAll(/href="([^"]+)"/g)].map(m => m[1]), paths);
    const active = { 'accounts.html':'/accounts', 'index.html':'/', 'usage.html':'/usage' };
    assert.ok(nav.includes('href="'+active[page]+'" aria-current="page"'));
    if (page !== 'accounts.html') assert.match(html, /href="\/accounts" __ACCOUNT_NAV_HIDDEN__/);
  }
  const listeners = {}, register = (event, fn) => { listeners[event] = fn; };
  const toggle = {addEventListener:register, setAttribute(key, value) { this[key] = value; }};
  const icon = {dataset:{icon:'moon'}};
  const root = {dataset:{}};
  const storageDenied = () => { throw Error('storage unavailable'); };
  vm.runInNewContext(readFileSync(join(__dirname, 'monitor-shell.js'), 'utf8'), {
    document:{documentElement:root, querySelector:() => toggle, querySelectorAll:() => [icon], addEventListener:register},
    window:{addEventListener:register}, localStorage:{getItem:storageDenied, setItem:storageDenied}
  });
  listeners.DOMContentLoaded();
  assert.match(icon.innerHTML, /<svg aria-hidden="true"/);
  assert.equal(root.dataset.hubTheme, 'light');
  listeners.click();
  assert.equal(root.dataset.hubTheme, 'dark');
  assert.equal(toggle['aria-pressed'], 'true');
  listeners.storage({key:'sub2api-ops-theme', newValue:'light'});
  assert.equal(root.dataset.hubTheme, 'light');
  assert.equal(toggle['aria-pressed'], 'false');
});

test('pilot summaries show fresh independent TPS alerts and hide stale recommendations', () => {
  const js = readFileSync(join(__dirname, 'accounts.js'), 'utf8');
  const start = js.indexOf('function tuningSummary(');
  const context = {esc: text => text, schedulingEnabled: false, sampleFormatter: {format: () => '12:00'}};
  vm.runInNewContext(js.slice(start, js.indexOf("\nel('rows').addEventListener", start)), context);
  const score = {at: Date.now()/1000, full: 1, behind: 1, worst: 6, low_tps: 3, tps_count: 10, warning: true};
  const tuning = {score, selected: true};
  const render = () => context.tuningSummary({tuning});
  assert.match(render(), /单类异常，仅观察.*TPS 预警.*3\/10/);
  tuning.tps_enabled = true;
  score.tps_new = 6;
  assert.match(render(), /本次 TPS 新样本 6\/10/);
  score.at -= 300;
  assert.match(render(), /样本已过期/);
  assert.doesNotMatch(render(), /TPS 预警/);
  tuning.waiting_503 = true;
  assert.match(render(), /503 移组待复核/);
  tuning.rest_until = Date.now()/1000;
  assert.match(render(), /静置至 12:00/);
  assert.doesNotMatch(render(), /待复核/);
});
