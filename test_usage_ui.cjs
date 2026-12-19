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

test('rolling boundary keeps nonzero microseconds and removes only exact empty endpoint', () => {
  for (const [fraction,expected] of [['',24],['.000000',24],['.000001',25],['.850000',25]]) {
    const end='2026-12-19T11:00:00'+fraction+'+08:00';
    const x=run('trendRows('+JSON.stringify({start:'2026-12-18T11:00:00'+fraction+'+08:00',end,
      trend:[]})+',"hour")');
    assert.equal(x.length,expected);
  }
});

test('today retains reported hours in chart and Excel and flags an amount-only mismatch', async () => {
  const nodes={basis:{value:'actual_cost',selectedOptions:[{textContent:'实际扣费'}]},
      price:{value:''},members:{querySelectorAll(){return [{value:''}]}},unit:{value:'hour'}};
  const document={getElementById:id=>nodes[id]??={setAttribute(){}},createElement:()=>({click(){}})};
  const row={requests:1,input_tokens:2,output_tokens:2,total_tokens:4,cache_creation_tokens:0,
      cache_read_tokens:0,actual_cost:1,cost:1};
  const report={start:'2026-12-19',end:'2026-12-19',summary:{...row},accounts:[{...row,id:'1',name:'A'}],
      trend:[{...row,date:'2026-12-19 11:00'}]};
  let blob;
  const ctx=vm.createContext({document,report,Blob,TextEncoder,setTimeout:()=>{},URL:{createObjectURL:b=>{blob=b;return 'local'}}});
  const run=s=>vm.runInContext(s,ctx);
  run(script.replace(/init\(\);\s*$/, '')+'\nrenderCalculator=()=>{};let actualRows;renderTrend=rows=>actualRows=rows;current=report;');
  for(const [seconds,amount] of [[0,1],[-1,1],[0,2]]){
    report.summary.actual_cost=amount;
    report.accounts[0].actual_cost=amount;
    ctx.stamp=Date.parse('2026-12-19T11:00:00+08:00')+seconds*1000;
    run('Date.now=()=>stamp;render(current);exportReport()');
    const sheets=Buffer.from(await blob.arrayBuffer()).toString().match(/<sheetData>[\s\S]*?<\/sheetData>/g);
    const count=run('actualRows.reduce((s,r)=>s+r.requests,0)');
    const present=sheets[1].includes('2026-12-19 11:00');
    const note=nodes.notice.textContent;
    assert.equal(count, 1);
    assert.ok(present);
    assert.equal(Boolean(note), amount !== 1);
  }
});
