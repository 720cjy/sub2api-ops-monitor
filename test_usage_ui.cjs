const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');

const script = readFileSync(join(__dirname, 'usage.js'), 'utf8');
const html = readFileSync(join(__dirname, 'usage.html'), 'utf8');
const context = vm.createContext({URLSearchParams, AbortController, TextEncoder, Blob});
const run = source => vm.runInContext(source, context);
run(script.replace(/init\(\);\s*$/, ''));

test('usage opens today with all screenshot presets, and fills gaps in Beijing time', () => {
  assert.equal(run('range.range'), 'today');
  assert.match(html, /data-range="today" aria-pressed="true">今天/);
  for (const name of ['yesterday','24h','7d','14d','30d','month','last_month']) {
    assert.ok(html.includes('data-range="' + name + '"'));
  }
  const days = run("trendRows({start:'2028-02-28',end:'2028-03-01',trend:[{date:'2028-02-29',requests:4}]},'day')");
  assert.equal(days.length, 3);
  assert.equal(days[1].requests, 4);
  assert.equal(days[2].requests, 0);
  const hours = run("trendRows({start:'2024-02-28',end:'2024-02-28',trend:[]},'hour')");
  assert.equal(hours.length, 24);
  assert.equal(hours[0].date, '2024-02-28 00:00');
  assert.equal(run('compact(2130000000)'), '2.13B');
  assert.equal(run('money(0)'), '$0.0000');
});

test('selected groups de-duplicate accounts, costs sum and duration is request-weighted', () => {
  run("catalog={accounts:[{id:'1'},{id:'2'}],groups:[{id:'3',members:['1']},{id:'4',members:['1','2']}]}");
  assert.equal(run("members('groups',['3','4']).length"), 2);
  const summary = run(`combine([1,3].map(n=>({
    summary: {requests:n, cost:3, actual_cost:4, account_cost:2, average_duration_ms:n*100},
    trend:[], account:{id:n}
  }))).summary`);
  assert.equal(summary.average_duration_ms, 250);
  assert.equal(summary.account_cost, 4);
  assert.equal(summary.actual_cost, 8);
  assert.equal(summary.cost, 6);
  assert.equal(run("splitPrice('100',3).join(',')"), '33.34,33.33,33.33');
  assert.equal(run("ratio('100',200)"), '0.5000x');
  assert.equal(run("ratio('100',0)"), '—');
  assert.equal(run("ratio('',200)"), '—');
});

test('an older response cannot replace a newly chosen range', async () => {
  const nodes = {};
  context.document = {getElementById: id => nodes[id] ??= {setAttribute() {}, value:'hour'}};
  const calls = [];
  context.fetch = url => new Promise(resolve => calls.push({url, resolve}));
  run('let shown; render = report => { shown = report.start; };');
  const first = run('load()');
  const next = run("range={range:'7d'};load()");
  assert.match(calls[0].url, /range=today/);
  assert.match(calls[1].url, /range=7d/);
  calls[1].resolve({ok:true, json:async () => ({start:'recent'})});
  await next;
  calls[0].resolve({ok:true, json:async () => ({start:'late'})});
  await first;
  assert.equal(run('shown'), 'recent');
});

test('calendar report does not publish an account total from an obsolete group roster', async () => {
  const nodes = {};
  context.document = {getElementById: id => nodes[id] ??= {setAttribute() {}, value:'hour'}};
  const accounts = [{id:'1',name:'A'}, {id:'2',name:'B'}];
  const requests = [];
  let catalogReads = 0;
  context.fetch = async url => {
    requests.push(url);
    const result = url === '/api/usage/catalog' ? {accounts, groups:[{
      id:'3', members: ++catalogReads === 1 ? ['1','2'] : ['2'],
    }]} : {start:'2026-12-24',end:'2026-12-24',trend:[],
      summary:{requests:1,cost:1,actual_cost:1,account_cost:1,average_duration_ms:500}};
    return {ok:true, json:async () => result};
  };
  run("scope={mode:'groups',ids:['3']}; range={range:'today'}; shown=null");
  await run('load()');
  assert.equal(requests.filter(path => path === '/api/usage/catalog').length, 2);
  assert.equal(run('current'), null);
  assert.equal(run('shown'), null);
  assert.match(nodes.notice.textContent, /查询期间账号或分组成员已变化/);
  run("scope={mode:'all',ids:[],title:'全部账号'}");
});

function rollingPage(rosters, ids = ['3'], mode = 'groups') {
  const nodes = {};
  const requests = [];
  const fixture = vm.createContext({
    AbortController, URLSearchParams,
    document:{getElementById:id => nodes[id] ??= {setAttribute() {}, value:'hour'}},
    publish: report => {
      fixture.shown = report;
      nodes.export.disabled = false;
    },
    fetch: async url => {
      requests.push(url);
      const data = url === '/api/usage/catalog' ? await rosters.shift() :
        {start:'2026-12-23T17:00:00+08:00', end:'2026-12-24T17:00:00+08:00'};
      return {ok:true, json:async () => data};
    },
  });
  const evaluate = source => vm.runInContext(source, fixture);
  evaluate(script.replace(/init\(\);\s*$/, ''));
  evaluate(`render=publish; range={range:'24h'}; scope=${JSON.stringify({mode, ids, title:'测试'})}; current={}`);
  return {evaluate, nodes, requests, fixture};
}

const rollingAccounts = [{id:'1', name:'A'}, {id:'2', name:'B'}];
const rollingDirectory = (groups, accounts = rollingAccounts) => ({accounts, groups});
const rollingGroup = (members, id = '3') => ({id, members});

test('rolling group reports invalidate old results and export for changes to the selected roster', async () => {
  const first = rollingDirectory([rollingGroup(['1']), rollingGroup(['1'], '4')]);
  for (const groups of [
    [rollingGroup(['1','2']), rollingGroup(['1'], '4')],
    [rollingGroup([]), rollingGroup([], '4')],
    [rollingGroup(['1'])],
    [rollingGroup(['2']), rollingGroup(['2'], '4')],
  ]) {
    const {evaluate, nodes, requests, fixture} = rollingPage([first, rollingDirectory(groups)], ['3','4']);
    await evaluate('load()');
    assert.deepEqual(requests.map(url => url.split('?')[0]), ['/api/usage/catalog','/api/usage','/api/usage/catalog']);
    assert.match(requests[1], /account_id=1$/);
    assert.equal(evaluate('current'), null);
    assert.equal(fixture.shown, undefined);
    assert.equal(nodes.content.hidden, true);
    assert.equal(nodes.export.disabled, true);
    assert.doesNotThrow(() => evaluate('exportReport()'));
    assert.match(nodes.notice.textContent, /查询期间账号或分组成员已变化/);
  }
});

test('rolling reports accept a reordered group roster and preserve individual and all scopes', async () => {
  const first = rollingDirectory([rollingGroup(['1','2'])]);
  const reordered = rollingDirectory([rollingGroup(['2','1'])], [...rollingAccounts].reverse());
  for (const [mode, ids, directories, count, filter] of [
    ['groups', ['3'], [first, reordered], 2, /account_id=1%2C2$/],
    ['accounts', ['1'], [first], 1, /account_id=1$/],
    ['all', [], [], 0, /granularity=hour$/],
  ]) {
    const {evaluate, nodes, requests, fixture} = rollingPage(directories, ids, mode);
    await evaluate('load()');
    assert.deepEqual(fixture.shown, evaluate('current'));
    assert.ok(fixture.shown);
    assert.equal(nodes.export.disabled, false);
    assert.equal(requests.filter(url => url === '/api/usage/catalog').length, count);
    assert.match(requests.find(url => url.startsWith('/api/usage?')), filter);
  }
});

test('cancelling or superseding a rolling directory recheck cannot publish its late response', async () => {
  const roster = rollingDirectory([rollingGroup(['1'])]);
  for (const replaced of [false, true]) {
    let release;
    const held = new Promise(resolve => {release = resolve;});
    const {evaluate, nodes, requests, fixture} = rollingPage([roster, held]);
    const first = evaluate('load()');
    await new Promise(setImmediate);
    assert.equal(requests.at(-1), '/api/usage/catalog');
    if (replaced) await evaluate("scope={mode:'all',ids:[]}; range={range:'today'}; load()");
    else evaluate('pending.abort()');
    release(rollingDirectory([rollingGroup(['2'])]));
    await first;
    if (replaced) {
      assert.ok(fixture.shown);
      assert.match(nodes.status.textContent, /已更新/);
    } else {
      assert.equal(fixture.shown, undefined);
      assert.equal(nodes.export.disabled, true);
      assert.equal(nodes.status.textContent, '已取消查询');
    }
    assert.equal(nodes.notice.textContent, '');
  }
});

test('spreadsheet contains numeric cells and treats untrusted names as literal text', async () => {
  const bytes = Buffer.from(await run("workbook([['汇总',[['=1+1 & <test>', 100]]]])").arrayBuffer());
  assert.equal(bytes.readUInt32LE(0), 0x04034b50);
  assert.match(bytes.toString(), /inlineStr.*=1\+1 &amp; &lt;test&gt;.*<v>100<\/v>/);
  assert.doesNotMatch(bytes.toString(), /<f>/);
});

test('rolling reports exclude the exact upper boundary', () => {
  const rows = run(`trendRows({start:'2026-12-12T00:00:00+08:00',
    end:'2026-12-13T00:00:00+08:00',trend:[]}, 'hour')`);
  assert.equal(rows.length, 24);
  assert.equal(rows.at(-1).date, '2026-12-12 23:00');
});

test('budget waits are cancellable and retry the same query', async () => {
  let retry;
  let calls = 0;
  context.setTimeout = fn => { retry = fn; };
  context.clearTimeout = () => { retry = null; };
  context.document = {getElementById: () => ({})};
  context.fetch = async () => ++calls === 2 ? {ok:true, json:async () => ({done:true})} :
    {ok:false, status:429, json:async () => ({retry_after:5})};
  const result = run("get('/api/usage', new AbortController().signal)");
  await new Promise(setImmediate);
  retry();
  assert.equal((await result).done, true);
  const cancelled = run("const controller = new AbortController(); get('/api/usage', controller.signal)");
  await new Promise(setImmediate);
  run("controller.abort()");
  await assert.rejects(cancelled, {name:'AbortError'});
  assert.equal(retry, null);
  assert.equal(calls, 3);
});

test('a missing cache breakdown never shows NaN or prevents costs from rendering', () => {
  const nodes = {};
  context.document = {getElementById: id => nodes[id] ??= {}};
  context.summary = {requests:1, total_tokens:5, input_tokens:3, output_tokens:2,
    cache_creation_tokens:0, cache_read_tokens:0, actual_cost:0.01};
  run('renderMetrics(summary)');
  assert.equal(nodes.cache.textContent, '缓存 0');
  delete context.summary.cache_read_tokens;
  run('renderMetrics(summary)');
  assert.equal(nodes.cache.textContent, '缓存 —');
  assert.equal(run('fmt(summary.cache_read_tokens)'), '—');
  assert.equal(nodes.cache.title, '');
  assert.equal(nodes.actual.textContent, '$0.0100');
});
