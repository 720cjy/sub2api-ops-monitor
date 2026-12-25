const assert = require('node:assert/strict');
const {webcrypto} = require('node:crypto');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = ['schedule.js', 'accounts.js'].map(file => readFileSync(join(__dirname, file), 'utf8')).join('\n');
const path = '/api/accounts/21/schedulable';
const status = schedulable => ({id:21, schedulable, healthy:schedulable === true,
  status:schedulable ? '正常' : '调度停止', status_category:schedulable ? 'normal' : 'stopped'});
const delay = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return {resolve, promise}; };

async function page(onRequest, storage = new Map(), clock = {}) {
  const elements = new Map(), listeners = [], requests = [], prompts = [];
  const detailListeners = [];
  const row = () => ({...status(true), name:'测试账号', groups:[]});
  const snapshot = () => ({accounts:[row()], updated_at:new Date().toISOString(), scheduling_enabled:true});
  function element(id) {
    if (!elements.has(id)) elements.set(id, {value:'', options:[], dataset:{}, replaceChildren() { this.innerHTML = ''; }, querySelector:() => null,
      show() { this.open = true; this.modal = false; },
      showModal() { this.open = true; this.modal = true; },
      close() { this.open = false; },
      addEventListener(type, fn) {
        if (id === 'rows' && type === 'click') listeners.push(fn);
        if (id === 'detail-content' && type === 'click') detailListeners.push(fn);
        if (id === 'account-overview' && type === 'click') this.click = fn;
      }});
    return elements.get(id);
  }
  const context = vm.createContext({
    document:{getElementById:element, querySelectorAll:key => key === '[data-status-jump]' ? clock.statusLinks || [] : [],
      querySelector:() => ({content:'page-token'}),
      addEventListener(type, fn) { if (type === 'visibilitychange') clock.onVisibility = fn; },
      hidden:clock.hidden ?? true}, window:{addEventListener() {},
      matchMedia:() => ({matches:clock.compact || false, addEventListener() {}})},
    history:{replaceState() {}}, location:{href:clock.href || 'https://test.invalid/accounts', assign:clock.assign},
    crypto:webcrypto, sessionStorage:{getItem:k => storage.get(k), setItem:(k,v) => storage.set(k,v)},
    Option:class {}, URL, AbortSignal, Date:clock.Date || Date,
    setTimeout:clock.setTimeout || (() => {}), clearTimeout:clock.clearTimeout || (() => {}),
    confirm(message) { prompts.push(message); return true; },
    async fetch(url, options) {
      const method = options.method || 'GET';
      requests.push({url, method, options});
      const custom = await onRequest(url, options);
      if (custom) return custom;
      assert.equal(url, '/api/accounts');
      return Response.json(snapshot());
    }
  });
  vm.runInContext(script, context);
  await vm.runInContext('refreshAccounts()', context);
  async function click(check) {
    const event = {target:{closest:s => s === 'button[data-schedule]' ? {dataset:{schedule:'21', check}} : null}};
    for (const listener of listeners) await listener(event);
  }
  async function cardQuery() {
    const button = {dataset:{account:'21', cardAction:'query'}, getAttribute:() => null};
    const event = {target:{closest:s => s === 'button[data-card-action]' ? button : null}};
    for (const listener of listeners) await listener(event);
    vm.runInContext('render()', context);
  }
  const html = () => element('rows').innerHTML;
  async function fold(key) {
    const event = {target:{closest:s => s === 'button[data-fold]' ? {dataset:{fold:key}} : null}};
    for (const listener of listeners) await listener(event);
  }
  async function viewAccount(id) {
    const trigger = {dataset:{viewAccount:String(id)}, closest:() => ({hidden:false}), setAttribute() {}};
    const event = {target:{closest:s => s === 'button[data-view-account]' ? trigger : null}};
    for (const listener of listeners) await listener(event);
  }
  async function resume() {
    const button = {dataset:{tuningResume:'21'}};
    const event = {target:{closest:s => s === 'button[data-tuning-resume]' ? button : null}};
    for (const listener of listeners) await listener(event);
  }
  return {click, fold, viewAccount, cardQuery, resume, html, requests, prompts, element,
    async detailAction(attribute, action) {
      const target = {closest:s => s === 'button[data-'+attribute+']' ?
        {dataset:{[attribute === 'timed-rest' ? 'timedRest' : 'sitePriority']:action}} : null};
      for (const listener of detailListeners) await listener({target});
    },
    setHidden(hidden) { context.document.hidden = hidden; clock.onVisibility(); },
    meta:() => element('meta').textContent,
    nextDelay:() => vm.runInContext('nextRefresh - Date.now()', context),
    refresh:() => vm.runInContext('refreshAccounts()', context)};
}

test('extra-group review, resume and refresh stay scoped while the account switch stays site-wide', async () => {
  const scope = '?tuning_group=20';
  const link = {href:'https://test.invalid/accounts?status=error#account-list', dataset:{statusJump:'error'},
    addEventListener(){}, removeAttribute(){}, setAttribute(){}};
  let assigned, hold = true, scheduled = false;
  const review = {account_id:21, operation_id:'c'.repeat(32), phase:'policy', action:'adjust',
    before:{priority:1, concurrency:4}, after:{priority:2, concurrency:4}};
  let reviews = [review];
  const ui = await page((url, options) => {
    if (url === '/api/accounts'+scope || url === '/api/accounts/refresh'+scope) {
      return Response.json({accounts:[{...status(scheduled), name:'Fixture', groups:[],
          tuning:{can_resume:true,hold}}], updated_at:new Date().toISOString(),
        scheduling_enabled:true,tuning_reviews:reviews,tuning_group_id:20,
        tuning_group_options:[{id:19,label:'A'},{id:20,label:'<B>'}]});
    }
    if (url === path) {
      scheduled = true;
      return Response.json({...status(true),outcome:'confirmed',tuning_hold:false,tuning_resumed:true});
    }
    if (url === '/api/tuning/close-review'+scope) {
      reviews = [];
      return Response.json({closed:true});
    }
    if (url === '/api/accounts/21/tuning/resume'+scope) {
      hold = false;
      return Response.json({resumed:true});
    }
    throw Error('unexpected path '+url);
  }, new Map(), {href:'https://test.invalid/accounts?status=error&tuning_group=20',
    statusLinks:[link], assign:href => { assigned = new URL(href); }});
  assert.equal(ui.requests[0].url, '/api/accounts'+scope);
  assert.equal(new URL(link.href).searchParams.get('tuning_group'), '20');
  const select = ui.element('account-tuning-group');
  assert.equal(select.value,'20');
  assert.match(select.innerHTML,/&lt;B&gt;/);
  assert.equal(ui.element('tuning-home').href,'/?tuning_group=20#tuning');
  await ui.element('refresh').onclick();
  assert.equal(ui.requests.at(-1).url,'/api/accounts/refresh'+scope);
  await ui.element('tuning-review').onclick();
  assert.equal(ui.element('tuning-review').hidden,true);
  assert.match(ui.prompts[0], /分组 #20/);
  await ui.click();
  assert.equal(ui.requests.at(-1).url,'/api/accounts'+scope);
  assert.doesNotMatch(ui.element('schedule-notice').textContent, /已解除自动调参暂挂/);
  assert.match(ui.html(), /data-tuning-resume="21"/);
  await ui.resume();
  assert.doesNotMatch(ui.html(), /data-tuning-resume="21"/);
  assert.deepEqual(ui.requests.filter(r=>r.method==='POST').map(r=>r.url),[
    '/api/accounts/refresh'+scope, '/api/tuning/close-review'+scope, path, '/api/accounts/21/tuning/resume'+scope]);
  select.value='19';
  select.onchange();
  assert.equal(assigned.searchParams.get('tuning_group'),'19');
  assert.equal(assigned.searchParams.get('status'),'error');
});

test('a response for a different tuning group clears the previous review and held account', async () => {
  let group = 20;
  const ui = await page(() => Response.json({accounts:[{...status(true), name:'Fixture', groups:[],
    tuning:{can_resume:true,hold:true}}],updated_at:new Date().toISOString(),scheduling_enabled:true,
    tuning_group_id:group,tuning_reviews:[{account_id:21,operation_id:'a'.repeat(32)}]}),
    new Map(), {href:'https://test.invalid/accounts?tuning_group=20'});
  assert.equal(ui.element('tuning-review').hidden,false);
  group=19;
  await ui.refresh();
  assert.equal(ui.element('tuning-review').hidden,true);
  assert.doesNotMatch(ui.html(), /data-tuning-resume/);
  assert.match(ui.meta(), /分组/);
  assert.ok(ui.nextDelay()>10000);
});

test('an invalid group URL cannot default to another profile or poll continuously', async () => {
  for(const search of ['?tuning_group=', '?tuning_group=19&tuning_group=20', '?tuning_group=-1']) {
    const ui = await page(() => null, new Map(), {href:'https://test.invalid/accounts'+search});
    assert.equal(ui.requests.length,0);
    assert.match(ui.meta(), /分组/);
    assert.ok(ui.nextDelay()>10000);
  }
});

test('an older account poll cannot reinstate the reviewed ticket for an extra group', async () => {
  const scope='?tuning_group=20';
  const review = {account_id:21, operation_id:'c'.repeat(32), phase:'policy', action:'adjust',
    before:{priority:1, concurrency:4}, after:{priority:2, concurrency:4}};
  const response = reviews => Response.json({accounts:[],updated_at:new Date().toISOString(),
    scheduling_enabled:true,tuning_group_id:20,tuning_reviews:reviews});
  const old = delay();
  let reads=0;
  const ui = await page(url => {
    if (url === '/api/accounts'+scope) return ++reads === 2 ? old.promise : response(reads===1 ? [review] : []);
    return Response.json({closed:true});
  }, new Map(), {href:'https://test.invalid/accounts'+scope});
  const earlier = ui.refresh();
  const closing = ui.element('tuning-review').onclick();
  await new Promise(setImmediate);
  old.resolve(response([review]));
  await Promise.all([earlier, closing]);
  assert.equal(reads,3);
  assert.equal(ui.element('tuning-review').hidden,true);
});

test('whole-site manual changes recheck the selected tuning profile and account switch', async () => {
  const scope = '?tuning_group=20';
  let hold = false, scheduled = true;
  const ui = await page((url, options) => {
    if(url === '/api/accounts'+scope) return Response.json({
      accounts:[{...status(scheduled), name:'Fixture', groups:[], tuning:{can_resume:true, hold}}],
      updated_at:new Date().toISOString(), tuning_group_id:20,
      current_operator:'alice', scheduling_enabled:true, manual_priority_enabled:true, manual_rest_enabled:true});
    const payload = JSON.parse(options.body);
    if (url === '/api/accounts/21/site-priority') {
      if (payload.action === 'inspect') return Response.json({priority:1, groups:[20], ref:'a'.repeat(32)});
      hold=true;
      return Response.json({outcome:'confirmed',priority:2});
    }
    if (url === '/api/accounts/21/manual-rest') {
      if(payload.action === 'inspect') return Response.json({schedulable:true, groups:[20], rest:null, ref:'b'.repeat(32)});
      scheduled=false;
      return Response.json({outcome:'resting'});
    }
    throw Error('unexpected path '+url);
  }, new Map(), {href:'https://test.invalid/accounts'+scope});
  await ui.fold('normal');
  await ui.viewAccount(21);
  await ui.detailAction('site-priority', 'inspect');
  Object.assign(ui.element('site-priority-value'), {valueAsNumber:2, checkValidity:()=>true});
  await ui.detailAction('site-priority', 'change');
  assert.match(ui.html(), /data-tuning-resume="21"/);
  await ui.detailAction('timed-rest', 'inspect');
  Object.assign(ui.element('timed-rest-minutes'), {valueAsNumber:30, reportValidity:()=>true});
  Object.assign(ui.element('timed-rest-reason'), {value:'计划维护', reportValidity:()=>true});
  await ui.detailAction('timed-rest', 'start');
  assert.match(ui.html(), /aria-checked="false"/);
  assert.doesNotMatch(ui.html(), /data-tuning-resume="21"/);
  assert.deepEqual(ui.requests.filter(r=>r.method==='POST').map(r=>r.url),[
    '/api/accounts/21/site-priority','/api/accounts/21/site-priority',
    '/api/accounts/21/manual-rest','/api/accounts/21/manual-rest']);
});

test('resuming a held account needs no dialog and ignores pending or already resumed rows', async () => {
  let pending = true, hold = true;
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({accounts:[{...status(true), name:'Fixture', groups:[],
      tuning:{can_resume:true, hold, pending}}],updated_at:new Date().toISOString(),scheduling_enabled:true});
    assert.equal(url, '/api/accounts/21/tuning/resume');
    assert.equal(options.headers['X-Ops-Token'], 'page-token');
    hold = false;
    return Response.json({resumed:true});
  });
  await ui.resume();
  assert.equal(hold,true);
  pending = false;
  await ui.refresh();
  assert.match(ui.html(),/data-tuning-resume="21"/);
  await ui.resume();
  await ui.resume();
  assert.equal(hold,false);
  assert.equal(ui.requests.filter(r=>r.method==='POST').length,1);
  assert.equal(ui.prompts.length,0);
});

test('schedule confirms automatic pause and release without another request or dialog', async () => {
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({accounts:[{...status(true),name:'A',groups:[],
      tuning:{can_resume:true,hold:false}}], updated_at:new Date().toISOString(), scheduling_enabled:true});
    assert.equal(url, path);
    const on = JSON.parse(options.body).schedulable;
    return Response.json({...status(on),outcome:'confirmed',tuning_hold:!on,tuning_schedule_hold:!on,tuning_resumed:on});
  });
  await ui.click();
  assert.match(ui.element('schedule-notice').textContent, /自动调参已随调度暂停/);
  await ui.click();
  assert.match(ui.element('schedule-notice').textContent, /已解除自动调参暂挂/);
  assert.doesNotMatch(ui.html(), /data-tuning-resume/);
  assert.equal(ui.requests.filter(r=>r.method==='POST').length, 2);
  assert.equal(ui.prompts.length, 0);
});

test('a failed manual collection retries a recent stale snapshot within a minute', async () => {
  const ui = await page(() => Response.json({accounts:[], stale:true,
    updated_at:new Date(Date.now() - 300000).toISOString()}));
  assert.match(ui.meta(), /采集失败/);
  assert.ok(ui.nextDelay() > 0 && ui.nextDelay() <= 60000);
});

for (const code of [401, 302]) {
  test('expired access during scheduling clears the page even if an older directory arrives later ('+code+')', async () => {
    const list = delay();
    let waiting = false;
    const ui = await page((url, options) => {
      if (url === '/api/accounts' && waiting) return list.promise;
      if (url === path) {
        assert.equal(options.redirect, 'manual');
        return new Response(null, {status:code});
      }
    });
    waiting = true;
    const refresh = ui.refresh();
    await ui.click();
    assert.equal(ui.prompts.length, 0);
    assert.match(ui.meta(), /重新登录/);
    list.resolve(Response.json({accounts:[{...status(true), name:'过期的账号', groups:[]}],
      updated_at:new Date().toISOString(), scheduling_enabled:true}));
    await refresh;
    assert.doesNotMatch(ui.html(), /过期的账号|核对调度|role="switch"/);
    assert.match(ui.meta(), /重新登录/);
    assert.equal(ui.requests.filter(r => r.method === 'POST').length, 1);
  });
}

test('lost POST survives page reload, stale list and failed check; an account read alone verifies the late commit', async () => {
  let requestId, readAttempts = 0;
  const storage = new Map();
  const onRequest = (url, options) => {
    if (url === path && options.method === 'POST') {
      requestId = JSON.parse(options.body).operation_id;
      assert.match(requestId, /^[0-9a-f]{32}$/);
      throw new TypeError('connection lost');
    }
    if (url.startsWith(path+'?')) {
      assert.equal(url, path+'?operation_id='+requestId);
      assert.equal(options.method, 'GET');
      assert.equal(options.headers['X-Ops-Token'], 'page-token');
      readAttempts++;
      if (readAttempts === 1) return Response.json({outcome:'unavailable'}, {status:502});
      if (readAttempts === 2) return Response.json({id:21, outcome:'pending', operation_id:requestId, observed_schedulable:true});
      return Response.json({...status(false), outcome:'verified'});
    }
  };
  const first = await page(onRequest, storage);
  await first.click();
  await first.refresh();
  assert.match(first.html(), /核对调度/);
  const next = await page(onRequest, storage);
  assert.match(next.html(), /核对调度/);
  await next.click('read');
  assert.match(next.html(), /核对调度/);
  assert.doesNotMatch(next.html(), /确认核对并解锁/);
  await next.click('read');
  assert.match(next.html(), /确认核对并解锁/);
  await next.click('read');
  assert.match(next.html(), /aria-checked="false"/);
  assert.equal([...first.requests, ...next.requests].filter(r => r.method === 'POST').length, 1);
});

test('a directory GET started earlier cannot overwrite a confirmed switch', async () => {
  const data = delay();
  let blockList = false;
  const ui = await page((url, options) => {
    if (url === '/api/accounts' && blockList) return data.promise;
    if (url === path && options.method === 'POST') return Response.json({...status(false), outcome:'confirmed'});
  });
  blockList = true;
  const fetching = ui.refresh();
  await ui.click();
  data.resolve(Response.json({accounts:[{...status(true), name:'测试账号', groups:[]}],
    updated_at:new Date().toISOString(), scheduling_enabled:true}));
  await fetching;
  assert.match(ui.html(), /aria-checked="false"/);
  assert.doesNotMatch(ui.html(), /核对调度/);
});

test('explicit rejection restores the switch; a pending operation only unlocks after confirmed review', async () => {
  let change = 0, op;
  const ui = await page((url, options) => {
    if (!url.startsWith(path)) return;
    const body = options.body && JSON.parse(options.body);
    if (body?.acknowledge_operation_id) {
      assert.deepEqual(body, {acknowledge_operation_id:op});
      return Response.json({...status(true), outcome:'verified'});
    }
    if (body) {
      op = body.operation_id;
      if (++change === 1) return Response.json({...status(true), outcome:'rejected', error:'上游拒绝'}, {status:403});
    }
    return Response.json({id:21, outcome:'pending', operation_id:op, observed_schedulable:true});
  });
  await ui.click();
  assert.match(ui.html(), /aria-checked="true"/);
  await ui.click();
  assert.doesNotMatch(ui.html(), /确认核对并解锁/);
  await ui.click('read');
  assert.match(ui.html(), /确认核对并解锁/);
  await ui.click('ack');
  assert.match(ui.html(), /aria-checked="true"/);
  assert.equal(change, 2);
});

test('losing account visibility removes the review action and clears the tab request ID', async () => {
  const storage = new Map();
  let op, view;
  const ui = await page((url, options) => {
    if (url === '/api/accounts' && view)
      return Response.json({updated_at:new Date().toISOString(), scheduling_enabled:true, ...view});
    if (!url.startsWith(path)) return;
    if (options.body) op = JSON.parse(options.body).operation_id;
    return Response.json({id:21, outcome:'pending', operation_id:op, observed_schedulable:true});
  }, storage);
  await ui.click();
  await ui.click('read');
  assert.match(ui.html(), /确认核对并解锁/);
  const row = {...status(true), name:'测试账号', groups:[]};
  view = {accounts:[row], private_access_partial:true, verified_private_accounts:[]};
  await ui.refresh();
  assert.match(ui.html(), /核对调度/);
  assert.doesNotMatch(ui.html(), /确认核对并解锁/);
  view = {accounts:[]};
  await ui.refresh();
  assert.equal(storage.get('ops-schedule-pending-v1'), '[]');
  view = {accounts:[row]};
  await ui.refresh();
  assert.match(ui.html(), /aria-checked="true"/);
});

test('a partial list only offers a read; one authoritative detail unlocks an ordinary account', async () => {
  const row = {...status(true), name:'测试账号', groups:[]};
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({accounts:[row], updated_at:new Date().toISOString(),
      scheduling_enabled:true, private_access_partial:true, verified_private_accounts:[]});
    assert.equal(url, path);
    assert.equal(options.method, 'GET');
    return Response.json({...status(true), outcome:'verified'});
  });
  assert.match(ui.html(), /核对调度/);
  assert.doesNotMatch(ui.html(), /role="switch"/);
  await ui.click();
  assert.equal(ui.requests.length, 1);
  await ui.click('read');
  assert.match(ui.html(), /aria-checked="true"/);
});

test('localized receipt checks leave other accounts operable', async () => {
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({
      accounts:[{...status(true),name:'普通账号',groups:[]},
        {...status(true),id:22,name:'回执待核对',groups:[]}],
      updated_at:new Date().toISOString(), scheduling_enabled:true,
      private_access_partial:true, verified_private_accounts:[], schedule_review_accounts:[22],
    });
    assert.equal(url, path);
    assert.equal(options.method, 'POST');
    const request = JSON.parse(options.body);
    assert.equal(request.schedulable,false);
    return Response.json({...status(false),outcome:'confirmed',operation_id:request.operation_id});
  });
  assert.match(ui.html(), /role="switch" class="schedule-control" data-schedule="21"/);
  assert.match(ui.html(), /data-schedule="22" data-check="read"/);
  await ui.click();
  assert.match(ui.html(), /data-schedule="21" aria-checked="false"/);
});

for (const first of ['list', 'reply']) {
  test('another operator’s newer hold survives when the '+first+' arrives first', async () => {
    const list = delay(), reply = delay(), dispatched = delay();
    let waiting = false;
    const nextOp = 'b'.repeat(32);
    const ui = await page((url, options) => {
      if (url === '/api/accounts' && waiting) return list.promise;
      if (options.method === 'POST') {
        dispatched.resolve(JSON.parse(options.body).operation_id);
        return reply.promise;
      }
      if (url.startsWith(path)) return Response.json({id:21, outcome:'pending', operation_id:nextOp,
        schedule_revision:4, observed_schedulable:false});
    });
    const click = ui.click(), original = await dispatched.promise;
    waiting = true;
    const listing = ui.refresh();
    const oldReply = () => reply.resolve(Response.json({...status(false), outcome:'confirmed', operation_id:original,
      schedule_revision:3}));
    const newHold = () => list.resolve(Response.json({accounts:[{...status(null), name:'测试账号', groups:[],
      schedule_operation_id:nextOp, schedule_revision:4}], updated_at:new Date().toISOString(), scheduling_enabled:true}));
    if (first === 'list') {
      newHold(); await listing; oldReply(); await click;
    } else {
      oldReply(); await click; newHold(); await listing;
    }
    assert.match(ui.html(), /核对调度/);
    assert.doesNotMatch(ui.html(), /role="switch"/);
    await ui.click('read');
    assert.match(ui.html(), /确认核对并解锁/);
    assert.equal(ui.requests.filter(r => r.method === 'POST').length, 1);
  });
}

test('verifying a schedule in a partial list does not skip looking up that account’s card receipt', async () => {
  const row = {...status(true), name:'测试账号', groups:[], reset_cards_supported:true};
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({accounts:[row], updated_at:new Date().toISOString(),
      scheduling_enabled:true, reset_cards_enabled:true, private_access_partial:true, verified_private_accounts:[]});
    if (url === path) return Response.json({...status(true), outcome:'verified', schedule_revision:3});
    if (url.endsWith('/operations/latest')) return Response.json({operation:{id:'e'.repeat(32),
      seq:1, outcome:'confirmed', warning:'历史卡回执'}});
    if (url.endsWith('/reset-cards')) return Response.json({available_count:2, source:'live'});
    assert.fail('unexpected request '+url);
  });
  await ui.click('read');
  await ui.cardQuery();
  assert.equal(ui.requests.filter(r => r.url.endsWith('/operations/latest')).length, 1);
  assert.match(ui.html(), /历史卡回执/);
});

test('an authorized operator can close a removed account trial without a visible account row', async () => {
  let review = {account_id:99, operation_id:'b'.repeat(32), before:{concurrency:4, priority:2}, after:{concurrency:2, priority:3}};
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({accounts:[], updated_at:new Date().toISOString(),
      scheduling_enabled:true, tuning_review:review, tuning_health:{error:'采样暂时失败'}});
    assert.equal(url, '/api/tuning/close-review');
    assert.deepEqual(JSON.parse(options.body), {account_id:99, operation_id:'b'.repeat(32)});
    review = null;
    return Response.json({closed:true});
  });
  assert.equal(ui.element('tuning-review').hidden, false);
  assert.match(ui.element('tuning-health').textContent, /采样暂时失败/);
  await ui.element('tuning-review').onclick();
  assert.equal(ui.element('tuning-review').hidden, true);
  assert.equal(ui.requests.filter(r => r.method === 'POST').length, 1);
});

test('policy review can select a second account and keeps its operation bound across refreshes', async () => {
  const first = {account_id:21, operation_id:'a'.repeat(32), phase:'policy', action:'adjust',
    before:{priority:1, concurrency:4}, after:{priority:2, concurrency:4}};
  const second = {...first, account_id:22, operation_id:'b'.repeat(32)};
  let reviews = [first, second];
  const seen = [];
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({accounts:[], updated_at:new Date().toISOString(),
      scheduling_enabled:true, tuning_review:reviews[0], tuning_reviews:reviews});
    assert.equal(url, '/api/tuning/close-review');
    const payload = JSON.parse(options.body);
    seen.push(payload);
    if (payload.account_id === 21) return Response.json({error:'暂无法结案'}, {status:409});
    reviews = [first];
    return Response.json({closed:true});
  });
  const selector = ui.element('tuning-review-account');
  assert.equal(selector.hidden, false);
  assert.match(selector.innerHTML, /账号 21.*账号 22/);
  await ui.element('tuning-review').onclick();
  selector.value = second.operation_id;
  selector.onchange();
  reviews = [second, first];
  await ui.refresh();
  assert.equal(selector.value, second.operation_id);
  assert.match(ui.element('tuning-review').textContent, /账号 22/);
  await ui.element('tuning-review').onclick();
  assert.deepEqual(seen, [first, second].map(row => ({account_id:row.account_id, operation_id:row.operation_id})));
  assert.equal(selector.hidden, true);
  assert.match(ui.element('tuning-review').textContent, /账号 21/);
});

test('a return conflict shows the actual parameters and requires a separate bound confirmation', async () => {
  const review = {account_id:21, operation_id:'c'.repeat(32), phase:'policy', action:'return', return_group:19,
    before:{priority:1, concurrency:4}, after:{priority:1, concurrency:4}};
  const actual = {priority:2, concurrency:6};
  let active = true;
  const seen = [];
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({accounts:[], updated_at:new Date().toISOString(),
      scheduling_enabled:true, tuning_reviews:active ? [review] : []});
    assert.equal(url, '/api/tuning/close-review');
    seen.push(JSON.parse(options.body));
    if (seen.length === 1) return Response.json({error:'请核对实际值', parameter_conflict:{return_group:19, actual}}, {status:409});
    active = false;
    return Response.json({closed:true});
  });
  const conflict = ui.element('tuning-review-conflict');
  assert.equal(conflict.hidden, true);
  await conflict.onclick();
  assert.equal(seen.length, 0);
  await ui.element('tuning-review').onclick();
  const binding = {account_id:21, operation_id:review.operation_id};
  assert.deepEqual(seen, [binding]);
  assert.equal(conflict.hidden, false);
  await conflict.onclick();
  assert.match(ui.prompts.at(-1), /原分组 19，实际并发\/优先级为 6\/2，原操作目标为 4\/1/);
  assert.deepEqual(seen, [binding, {...binding, accept_parameter_conflict:true, observed_parameters:actual}]);
  assert.equal(conflict.hidden, true);
  assert.equal(ui.element('tuning-review').hidden, true);
});

test('an unhealthy account with scheduling off counts as stopped and has an icon-only switch', async () => {
  const ui = await page(() => Response.json({updated_at:new Date().toISOString(), scheduling_enabled:true,
    accounts:[{...status(false), name:'fixture', status_category:'error', status:'异常'}]}));
  assert.equal(ui.element('stopped').textContent, 1);
  assert.match(ui.html(), /role="switch"[^>]*aria-checked="false"[^>]*><\/button>/);
  assert.doesNotMatch(ui.html(), /调度已关/);
});

const visible = view => Array.from(view.html().matchAll(/<tr><td class="identity"><button[^>]*><strong>(.*?)<\/strong>/g), m => m[1]);
const sections = view => Array.from(view.html().matchAll(/data-fold="(\w+)"/g), m => m[1]);

test('independent account sections preserve session state, count overlaps once and never submit writes', async () => {
  const rows = [
    {...status(false), id:1, status:'异常', status_category:'error', name:'Error <one>', groups:['A']},
    {...status(false), id:2, name:'Stopped two', groups:['B']},
    {...status(true), id:3, name:'Healthy three'},
    {...status(true), id:4, name:'Limited four', status_category:'limited', status:'限流', healthy:false},
    {...status(true), id:5, name:'Expired five', expires_at:'2020-01-01T00:00:00Z'}
  ];
  const storage = new Map();
  const snapshot = () => Response.json({accounts:rows, updated_at:new Date().toISOString()});
  const ui = await page(snapshot, storage);
  assert.deepEqual(sections(ui), ['normal', 'expired', 'error', 'stopped']);
  assert.deepEqual(visible(ui), []);
  assert.equal(ui.element('stopped').textContent, 2);
  assert.equal((ui.html().match(/<strong>Error &lt;one&gt;<\/strong>/g) || []).length, 1);
  assert.match(ui.html(), /其中 1 个调度停止/);
  assert.match(ui.html(), /含 1 个限流/);
  assert.match(ui.meta(), /共 5 个账号 · 全部已折叠/);
  await ui.fold('normal');
  assert.deepEqual(visible(ui), ['Healthy three']);
  assert.match(ui.meta(), /显示 1 \/ 5 · 已折叠 4 个/);
  await ui.fold('expired');
  assert.deepEqual(visible(ui), ['Healthy three','Expired five']);
  await ui.fold('error');
  assert.match(ui.html(), /data-fold="error" aria-expanded="true"/);
  assert.match(ui.html(), /data-fold="stopped" aria-expanded="false"/);
  assert.deepEqual(visible(ui), ['Healthy three','Expired five','Error &lt;one&gt;','Limited four']);
  await ui.fold('stopped');
  assert.equal(visible(ui).length, 5);
  await ui.fold('error');
  await ui.fold('expired');
  await ui.refresh();
  const restored = await page(snapshot, storage);
  for (const view of [ui, restored]) {
    assert.deepEqual(visible(view), ['Healthy three','Stopped two']);
    assert.ok(view.requests.every(r => r.method === 'GET' && r.url === '/api/accounts'));
  }
  ui.element('search').value = 'error';
  ui.element('search').oninput();
  assert.deepEqual(visible(ui), ['Error &lt;one&gt;']);
  assert.doesNotMatch(ui.html(), /data-fold/);
  ui.element('search').value = '';
  ui.element('group-filter').value = 'A';
  ui.element('group-filter').onchange();
  assert.deepEqual(visible(ui), ['Error &lt;one&gt;']);
  ui.element('group-filter').value = '';
  ui.element('status-filter').value = 'stopped';
  await ui.refresh();
  assert.deepEqual(visible(ui), ['Error &lt;one&gt;', 'Stopped two']);
  ui.element('status-filter').value = '';
  await ui.refresh();
  assert.deepEqual(visible(ui), visible(restored));
  rows.splice(0, 2);
  rows.splice(1);
  await ui.refresh();
  assert.deepEqual(sections(ui), ['normal']);
  assert.doesNotMatch(ui.html(), /Error &lt;one&gt;|Stopped two/);
});

test('a pending scheduling operation stays discoverable when the error section is closed', async () => {
  const ui = await page(() => Response.json({updated_at:new Date().toISOString(), scheduling_enabled:true,
    accounts:[{...status(false), name:'Pending', schedule_operation_id:'b'.repeat(32)}]}));
  assert.match(ui.html(), /data-fold="error" aria-expanded="false".*1 个待核对/);
  await ui.fold('error');
  assert.match(ui.html(), /核对调度/);
  assert.equal(ui.requests.length, 1);
});

test('expired rows override healthy, error, limited and stopped without losing their diagnostic flags', async () => {
  const past = '2026-12-15T09:00:00+08:00';
  const now = Date.parse(past);
  const rows = [
    {...status(true), id:1, name:'A', expires_at:past},
    {...status(false), id:2, name:'B', expires_at:past, status_category:'error', status:'异常'},
    {...status(false), id:3, name:'C', expires_at:past},
    {...status(true), id:4, name:'D', expires_at:past, status_category:'limited', status:'限流'},
    {...status(true), id:5, name:'E', expires_at:'invalid', proxy_name:'test', proxy_expires_at:past},
    {...status(true), id:6, name:'F', expires_at:'2026-12-18T01:00:00Z'},
    {...status(true), id:7, name:'G', expires_at:null}
  ];
  const ui = await page(() => Response.json({accounts:rows, updated_at:past}), new Map(),
    {Date:class extends Date { static now() { return now; } }});
  assert.deepEqual(sections(ui), ['normal', 'expired']);
  assert.equal(ui.element('expired').textContent, 4);
  assert.equal(ui.element('expiring').textContent, 1);
  assert.match(ui.element('account-overview').innerHTML, /正常账号 3 个/);
  assert.equal(ui.element('problem-count').textContent, '5 个账号需关注');
  assert.equal(ui.element('stopped').textContent, 2);
  assert.equal((ui.html().match(/class="identity"/g) || []).length, 7);
  await ui.fold('expired');
  assert.deepEqual(visible(ui), ['A', 'B', 'C', 'D']);
  assert.match(ui.html(), /class="pill expired">已过期/);
  assert.match(ui.html(), /其中 2 个调度停止/);
  for (const [status, names] of Object.entries({
    normal:['F','E','G'], expired:['A','B','C','D'], stopped:['B','C'], expiring:['F'],
    problem:['A','B','C','D','F'], error:['B'], limited:['D'], 'proxy-expiring':['E']
  })) {
    ui.element('status-filter').value = status;
    ui.element('search').oninput();
    assert.deepEqual(visible(ui), names, status);
    assert.doesNotMatch(ui.html(), /data-fold/);
  }
  assert.equal(ui.requests.length, 1);
});

test('expiry boundaries reclassify without polling, on return from background and after renewal', async () => {
  let now = Date.parse('2026-12-15T01:00:00Z');
  const timers = new Map();
  const clock = {
    hidden:false, Date:class extends Date { static now() { return now; } },
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; },
    clearTimeout(fn) { timers.delete(fn); }
  };
  const fire = ms => {
    const pair = [...timers].find(([, delay]) => delay === ms);
    assert.ok(pair, 'expected timer for '+ms+'ms');
    timers.delete(pair[0]);
    now += ms;
    pair[0]();
  };
  const row = {...status(true), name:'A', expires_at:new Date(now+1000).toISOString()};
  const soon = {...status(true), id:22, name:'B', expires_at:new Date(now+3*86400000+500).toISOString()};
  let denied = false;
  const ui = await page(() => denied ? new Response(null, {status:401})
    : Response.json({accounts:[row, soon], updated_at:new Date(now).toISOString()}), new Map(), clock);
  await ui.fold('normal');
  assert.deepEqual(visible(ui), ['A','B']);
  assert.equal(ui.element('expiring').textContent, 1);
  fire(500);
  assert.equal(ui.element('expiring').textContent, 2);
  fire(500);
  assert.equal(ui.element('expired').textContent, 1);
  assert.deepEqual(visible(ui), ['B']);
  await ui.fold('expired');
  assert.deepEqual(visible(ui), ['B','A']);
  assert.equal(ui.requests.length, 1);
  row.expires_at = new Date(now+2000).toISOString();
  await ui.refresh();
  assert.deepEqual(sections(ui), ['normal']);
  ui.setHidden(true);
  fire(2000);
  ui.setHidden(false);
  assert.deepEqual(sections(ui), ['normal','expired']);
  assert.deepEqual(visible(ui), ['B','A']);
  assert.equal(ui.requests.length, 2);
  row.expires_at = new Date(now+1500).toISOString();
  await ui.refresh();
  denied = true;
  await ui.refresh();
  assert.equal(ui.element('expired').textContent, '—');
  assert.equal(timers.size, 0);
  assert.doesNotMatch(ui.html(), /data-fold|class="identity"/);
});

test('expired accounts with uncertain dispatch stay in the expired section with a review badge', async () => {
  const ui = await page(() => Response.json({updated_at:new Date().toISOString(), scheduling_enabled:true,
    accounts:[{...status(false), name:'Pending', expires_at:'2020-01-01T00:00:00Z', schedule_operation_id:'b'.repeat(32)}]}));
  assert.deepEqual(sections(ui), ['expired']);
  assert.match(ui.html(), /data-fold="expired" aria-expanded="false".*1 个待核对/);
  await ui.fold('expired');
  assert.match(ui.html(), /核对调度/);
  assert.equal(ui.requests.length, 1);
});

test('section cards clear a filtered list and open the selected section without losing other folds', async () => {
  const accounts = [{...status(true), name:'North'}, {...status(false), name:'West', id:22}];
  const ui = await page(() => Response.json({accounts, updated_at:new Date().toISOString()}));
  const overview = ui.element('account-overview');
  assert.match(overview.innerHTML, /正常账号 1 个，占比 50%/);
  assert.match(overview.innerHTML, /过期账号 0 个，占比 0%" disabled/);
  await ui.fold('normal');
  ui.element('status-filter').value = 'normal';
  ui.element('search').value = 'Nor';
  ui.element('search').oninput();
  assert.deepEqual(visible(ui), ['North']);
  overview.click({target:{closest:() => ({dataset:{section:'stopped'}})}});
  assert.deepEqual(visible(ui), ['North','West']);
  assert.equal(ui.element('search').value, '');
  assert.equal(ui.element('status-filter').value, '');
  assert.equal(ui.requests.length, 1);
});

test('daily rates use Beijing even in a different browser zone and expire on resume before refresh', async () => {
  const template = readFileSync(join(__dirname, 'accounts.html'), 'utf8');
  assert.match(template, /缓存命中率 · 今日.*503 过载率 · 今日/);
  const stamp = '2026-12-31T15:59:57Z';
  let now = Date.parse(stamp) + 60000;
  const clock = {hidden:false, Date:class extends Date { static now() { return now; } }};
  const row = {...status(true), name:'A', cache_hit_rate_today:80,
    cache_sample_today:{requests:3, input_tokens:100, cache_read_tokens:80},
    overload_503_rate_today:25, overload_503_sample_today:{requests:4, overloaded:1}};
  const ui = await page(() => Response.json({accounts:[row], updated_at:stamp,
    cache_sampled_at:stamp, overload_503_enabled:true, overload_503_sampled_at:stamp},
    {headers:{Date:new Date(stamp).toUTCString()}}), new Map(), clock);
  await ui.fold('normal');
  await ui.viewAccount(row.id);
  assert.equal(ui.nextDelay(), 3000);
  const detail = ui.element('detail-content');
  for (const html of [ui.html(), detail.innerHTML]) {
    assert.match(html, /北京时间今日 00:00 起.*23:59:57.*80\.0%.*过载 503 1 次.*23:59:57.*25\.0%/);
  }
  ui.setHidden(true);
  now += 3000;
  ui.setHidden(false);
  for (const html of [ui.html(), detail.innerHTML]) {
    assert.doesNotMatch(html, /80\.0%|25\.0%|23:59:57/);
    assert.match(html, /待更新.*待更新/);
  }
});

test('account rows stop at current parameters and the snapshot time, keeping tuning evidence in details', async () => {
  const now = Date.now();
  const row = {...status(true), name:'Fixture', email:'ops@example.test', proxy_name:'IP_TEST',
    proxy_expires_at:new Date(now + 26*86400000).toISOString(), groups:[], concurrency:5, priority:4,
    tuning:{selected:true, current:{concurrency:1,priority:1}, verified_at:now/1000, source:'目录快照',
      tps_enabled:true, score:{at:now/1000, full:0, low_tps:0, tps_count:0, tps_new:0}, notice:'<tag>'}};
  const ui = await page(() => Response.json({accounts:[row],updated_at:new Date(now).toISOString()}));
  await ui.fold('normal');
  assert.match(ui.html(), /<strong>Fixture<\/strong><\/button><small class="account-email">ops@example\.test<\/small>.*IP_TEST.*IP 剩余 26 天.*并发 1 · 优先级 1<\/small><small><time>[^<]+<\/time><\/small><\/td>/);
  assert.doesNotMatch(ui.html(), /avatar|目录快照|采样截至|首字同类样本不足|本次 TPS 新样本|低于 15 tok|&lt;tag/);
  await ui.viewAccount(row.id);
  const details = ui.element('detail-content').innerHTML;
  assert.match(details, /优先级<\/dt><dd>1<.*&lt;tag&gt;.*采样截至.*首字同类样本不足.*本次 TPS 新样本 0\/10/);
  assert.match(details, /<small class="account-email">ops@example\.test<\/small>/);
  assert.doesNotMatch(details, /avatar|<tag>/);
});

test('parameter times show the verified timestamp without a source label or stale fallback', async () => {
  const now = Date.parse('2026-12-22T02:05:00Z');
  class Clock extends Date {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return now; }
  }
  const row = {...status(true), name:'Fixture', groups:[], tuning:{current:{priority:2, concurrency:1},
    source:'主站回读', verified_at:Date.parse('2026-12-22T02:03:41Z')/1000}};
  const ui = await page(() => Response.json({accounts:[row],updated_at:'2026-12-22T01:00:07Z'}),
    new Map(), {Date:Clock});
  await ui.fold('normal');
  assert.match(ui.html(), /<time>[^<]+:41<\/time>/);
  assert.doesNotMatch(ui.html(), /主站回读|目录快照/);
  row.tuning.verified_at = null;
  await ui.refresh();
  assert.doesNotMatch(ui.html(), /<time>|Invalid Date/);
});

test('desktop detail uses escaped snapshot fields, updates in place and clears on fold or filter', async () => {
  const row = {...status(true), name:'<img src=x>', email:'<svg>', proxy_name:'<i>', groups:['<b>'],
    priority:0, concurrency:4, used_7d_percent:22, cache_hit_rate_today:81, reset_card_shadow:'private-receipt'};
  const storage = new Map();
  const ui = await page(() => Response.json({accounts:[row],updated_at:new Date().toISOString()}), storage);
  await ui.fold('normal');
  assert.match(ui.html(), /并发 4 · 优先级 0<\/small><small><time>[^<]+<\/time>/);
  assert.doesNotMatch(ui.html(), /目录快照|avatar/);
  await ui.viewAccount(row.id);
  const dialog = ui.element('account-detail'), details = ui.element('detail-content');
  assert.equal(dialog.open, true);
  assert.equal(dialog.modal, false);
  assert.match(details.innerHTML, /&lt;img src=x&gt;.*&lt;svg&gt;.*&lt;b&gt;.*&lt;i&gt;/);
  assert.doesNotMatch(details.innerHTML, /<img|<svg|<button|private-receipt/);
  assert.match(details.innerHTML, /22%.*81\.0%.*优先级<\/dt><dd>0</);
  assert.equal(ui.requests.length, 1);
  assert.doesNotMatch([...storage.values()].join(''), /src=x|private-receipt|svg/);
  row.used_7d_percent = 66;
  await ui.refresh();
  assert.match(details.innerHTML, /66%/);
  assert.match(ui.html(), /aria-controls="account-detail" aria-expanded="true"/);
  await ui.fold('normal');
  assert.equal(dialog.open, false);
  assert.equal(details.innerHTML, '');
  await ui.fold('normal');
  await ui.viewAccount(row.id);
  ui.element('search').value = 'other';
  ui.element('search').oninput();
  assert.equal(dialog.open, false);
  assert.equal(details.innerHTML, '');
  assert.deepEqual(ui.requests.map(r => r.method), ['GET','GET']);
});

test('mobile detail clears on operator change, missing account and expired login', async () => {
  const row = {...status(true), name:'North'};
  const snapshot = {accounts:[row],updated_at:new Date().toISOString(),current_operator:'first'};
  let denied = false;
  const ui = await page(() => denied ? new Response(null, {status:403}) : Response.json(snapshot),
    new Map(), {compact:true});
  const dialog = ui.element('account-detail'), details = ui.element('detail-content');
  await ui.fold('normal');
  for (const revoke of [() => snapshot.current_operator = 'next', () => snapshot.accounts = [], () => denied = true]) {
    await ui.viewAccount(row.id);
    assert.equal(dialog.open, true);
    assert.equal(dialog.modal, true);
    revoke();
    await ui.refresh();
    assert.equal(dialog.open, false);
    assert.equal(details.innerHTML, '');
    if (!snapshot.accounts.length) {
      snapshot.accounts = [row];
      await ui.refresh();
    }
  }
  assert.equal(ui.element('account-overview').innerHTML, '');
  assert.match(ui.meta(), /重新登录/);
});

test('whole-site controls read current values and require confirmation for writes', async () => {
  let allowed = true;
  const priorityRef = 'a'.repeat(32), restRef = 'b'.repeat(32);
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({
      accounts:[{...status(true), name:'Fixture', groups:[]}], updated_at:new Date().toISOString(),
      current_operator:'alice', manual_priority_enabled:allowed, manual_rest_enabled:allowed});
    assert.equal(options.redirect, 'manual');
    assert.equal(options.headers['X-Ops-Token'], 'page-token');
    const payload = JSON.parse(options.body);
    if (url.endsWith('/site-priority')) {
      if (payload.action === 'inspect') return Response.json({priority:1, groups:[], ref:priorityRef});
      assert.deepEqual(payload, {action:'change', priority:0, ref:priorityRef});
      return Response.json({outcome:'confirmed'});
    }
    assert.equal(url, '/api/accounts/21/manual-rest');
    if (payload.action === 'inspect') return Response.json({schedulable:true, groups:[19], rest:null, ref:restRef});
    assert.deepEqual(payload, {action:'start', minutes:30, reason:'计划维护', ref:restRef});
    return Response.json({outcome:'resting'});
  });
  await ui.fold('normal');
  await ui.viewAccount(21);
  const panel = ui.element('detail-content');
  assert.match(panel.innerHTML, /人工优先级.*定时停调/);
  await ui.detailAction('site-priority', 'inspect');
  assert.match(panel.innerHTML, /当前 1.*无分组/);
  Object.assign(ui.element('site-priority-value'), {valueAsNumber:0, checkValidity:() => true});
  await ui.detailAction('site-priority', 'change');
  await ui.detailAction('timed-rest', 'inspect');
  assert.match(panel.innerHTML, /影响该账号所有接单.*分组 19/);
  Object.assign(ui.element('timed-rest-minutes'), {valueAsNumber:30, reportValidity:() => true});
  Object.assign(ui.element('timed-rest-reason'), {value:'计划维护', reportValidity:() => true});
  await ui.detailAction('timed-rest', 'start');
  assert.equal(ui.prompts.length, 2);
  assert.match(panel.innerHTML, /已暂停接单，等待到期恢复/);
  allowed = false;
  await ui.refresh();
  assert.doesNotMatch(panel.innerHTML, /data-site-priority|data-timed-rest/);
  const count = ui.requests.length;
  await ui.detailAction('timed-rest', 'start');
  assert.equal(ui.requests.length, count);
});

test('account details edit concurrency and groups, and name the missing prerequisite', async () => {
  let enabled = true;
  const ref = 'a'.repeat(32), sent = [];
  const ui = await page((url, options) => {
    if (url === '/api/accounts') return Response.json({accounts:[{...status(true), name:'Fixture', groups:[]}],
      updated_at:new Date().toISOString(), current_operator:'alice', scheduling_enabled:true,
      manual_priority_enabled:enabled, manual_config_enabled:enabled, manual_rest_enabled:false,
      manual_priority_reason:enabled ? '' : '服务端未开启 <x>', manual_rest_reason:'缺少全权密钥'});
    const payload = JSON.parse(options.body);
    sent.push(payload);
    if (payload.action === 'inspect') return Response.json({priority:1, concurrency:2, groups:[19], ref,
      group_choices:[{id:19,name:'<A>'},{id:28,name:'B'}]});
    return Response.json({outcome:'confirmed', priority:1, concurrency:payload.concurrency || 2, groups:[19]});
  });
  await ui.fold('normal');
  await ui.viewAccount(21);
  const panel = ui.element('detail-content');
  assert.match(panel.innerHTML, /定时停调.*不可操作：缺少全权密钥/);
  await ui.detailAction('site-priority', 'inspect');
  assert.match(panel.innerHTML, /data-site-group="19" checked/);
  assert.match(panel.innerHTML, /&lt;A&gt; #19/);
  Object.assign(ui.element('site-concurrency-value'), {valueAsNumber:5, checkValidity:() => true});
  await ui.detailAction('site-priority', 'concurrency');
  assert.deepEqual(sent.at(-1), {action:'change', concurrency:5, ref});
  await ui.detailAction('site-priority', 'inspect');
  await ui.detailAction('site-priority', 'groups');
  assert.deepEqual(sent.at(-1), {action:'change', group_ids:[19], ref});
  assert.match(ui.prompts.at(-1), /可能立即接单/);
  enabled = false;
  await ui.refresh();
  assert.match(panel.innerHTML, /人工调整.*不可操作：服务端未开启 &lt;x&gt;/);
  assert.doesNotMatch(panel.innerHTML, /data-site-priority/);
});

test('a link from another page opens the requested account once', async () => {
  const ui = await page(() => null, new Map(), {href:'https://test.invalid/accounts?account=21'});
  assert.equal(ui.element('account-detail').open, true);
  assert.match(ui.element('detail-content').innerHTML, /测试账号/);
});
