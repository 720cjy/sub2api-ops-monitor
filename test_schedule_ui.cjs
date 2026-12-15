const assert = require('node:assert/strict');
const {webcrypto} = require('node:crypto');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = readFileSync(join(__dirname, 'accounts.js'), 'utf8');
const path = '/api/accounts/21/schedulable';
const status = schedulable => ({id:21, schedulable, healthy:schedulable === true,
  status:schedulable ? '正常' : '调度停止', status_category:schedulable ? 'normal' : 'stopped'});
const delay = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return {resolve, promise}; };

async function page(onRequest, storage = new Map()) {
  const elements = new Map(), listeners = [], requests = [], prompts = [];
  const row = () => ({...status(true), name:'测试账号', groups:[]});
  const snapshot = () => ({accounts:[row()], updated_at:new Date().toISOString(), scheduling_enabled:true});
  function element(id) {
    if (!elements.has(id)) elements.set(id, {value:'', options:[], dataset:{}, replaceChildren() {}, querySelector:() => null,
      addEventListener(type, fn) { if (id === 'rows' && type === 'click') listeners.push(fn); }});
    return elements.get(id);
  }
  const context = vm.createContext({
    document:{getElementById:element, querySelectorAll:() => [], querySelector:() => ({content:'page-token'}),
      addEventListener() {}, hidden:true}, window:{addEventListener() {}}, location:{href:'https://test.invalid/accounts'},
    crypto:webcrypto, sessionStorage:{getItem:k => storage.get(k), setItem:(k,v) => storage.set(k,v)},
    Option:class {}, URL, AbortSignal, setTimeout() {}, clearTimeout() {},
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
  return {click, fold, cardQuery, html, requests, prompts, element, meta:() => element('meta').textContent,
    nextDelay:() => vm.runInContext('nextRefresh - Date.now()', context),
    refresh:() => vm.runInContext('refreshAccounts()', context)};
}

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
    assert.match(ui.prompts[0], /所有分组/);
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

test('an unhealthy account with scheduling off counts as stopped and has an icon-only switch', async () => {
  const ui = await page(() => Response.json({updated_at:new Date().toISOString(), scheduling_enabled:true,
    accounts:[{...status(false), name:'fixture', status_category:'error', status:'异常'}]}));
  assert.equal(ui.element('stopped').textContent, 1);
  assert.match(ui.html(), /role="switch"[^>]*aria-checked="false"[^>]*><\/button>/);
  assert.doesNotMatch(ui.html(), /调度已关/);
});

test('independent account sections preserve session state, count overlaps once and never submit writes', async () => {
  const rows = [
    {...status(false), id:1, status:'异常', status_category:'error', name:'Error <one>', groups:['A']},
    {...status(false), id:2, name:'Stopped two', groups:['B']},
    {...status(true), id:3, name:'Healthy three'},
    {...status(true), id:4, name:'Limited four', status_category:'limited', status:'限流', healthy:false}
  ];
  const storage = new Map();
  const snapshot = () => Response.json({accounts:rows, updated_at:new Date().toISOString()});
  const ui = await page(snapshot, storage);
  const visible = view => Array.from(view.html().matchAll(/<tr><td class="identity"><strong>(.*?)<\/strong>/g), m => m[1]);
  assert.deepEqual(visible(ui), ['Limited four', 'Healthy three']);
  assert.equal(ui.element('stopped').textContent, 2);
  assert.equal((ui.html().match(/<strong>Error &lt;one&gt;/g) || []).length, 1);
  assert.match(ui.html(), /其中 1 个调度停止/);
  assert.match(ui.meta(), /显示 2 \/ 4 · 已折叠 2 个/);
  await ui.fold('error');
  assert.match(ui.html(), /data-fold="error" aria-expanded="true"/);
  assert.match(ui.html(), /data-fold="stopped" aria-expanded="false"/);
  assert.equal(visible(ui)[0], 'Error &lt;one&gt;');
  await ui.fold('stopped');
  assert.equal(visible(ui).length, 4);
  await ui.fold('error');
  await ui.refresh();
  const restored = await page(snapshot, storage);
  for (const view of [ui, restored]) {
    assert.deepEqual(visible(view), ['Stopped two','Limited four','Healthy three']);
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
  await ui.refresh();
  assert.doesNotMatch(ui.html(), /data-fold|Error &lt;one&gt;|Stopped two/);
});

test('a pending scheduling operation stays discoverable when the error section is closed', async () => {
  const ui = await page(() => Response.json({updated_at:new Date().toISOString(), scheduling_enabled:true,
    accounts:[{...status(false), name:'Pending', schedule_operation_id:'b'.repeat(32)}]}));
  assert.match(ui.html(), /data-fold="error" aria-expanded="false".*1 个待核对/);
  await ui.fold('error');
  assert.match(ui.html(), /核对调度/);
  assert.equal(ui.requests.length, 1);
});
