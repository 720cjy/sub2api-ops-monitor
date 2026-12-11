const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

test('the home page opens today’s request logs and still switches tabs and date ranges', async () => {
  // Just after midnight in Shanghai, where the UTC date is still yesterday.
  process.env.TZ = 'Asia/Shanghai';
  const now = Date.parse('2026-12-09T00:17:32+08:00');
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
      addEventListener() {}};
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

  const urls = [];
  let finishToday;
  const todayResponse = new Promise(resolve => { finishToday = resolve; });
  const logs = model => ({total:5000000,source:'logs',rows:[{status:'success', model, created_at:new Date(now-1000).toISOString()}]});
  const context = vm.createContext({Date:Clock, setTimeout() {},
    document:{getElementById:get, querySelector:() => null,
      querySelectorAll:selector => selector === '.tab' ? tabs : selector === '.panel' ? [...panels.values()] : []},
    fetch:async url => {
      urls.push(url);
      const snapshot = !url.startsWith('/api/request-logs') ? {} : urls.length === 1 ? todayResponse : logs('six-hour-result');
      return {ok:true, json:async () => snapshot};
    }
  });
  vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
  await new Promise(setImmediate);
  assert.equal(urls[0], '/api/request-logs?start='+Date.parse('2026-12-09T00:00:00+08:00')+'&end='+now+'&page=1');
  assertTab('logs');

  tabs.find(b => b.dataset.tab === 'rotation-board').onclick();
  assertTab('rotation-board');
  assert.doesNotMatch(html, /api\/rotation\/(settings|toggle)/);
  assert.match(html, /并发与优先级/);
  vm.runInContext("renderTuningStatus({enabled:true, waiting:'等待完整采样'})", context);
  assert.equal(get('rotation').textContent, '自动调参已启用 · 等待完整采样');
  get('timeline-select').value = '6';
  const onChange = select.match(/onchange="([^"]+)"/)[1];
  vm.runInContext('(function(){'+onChange+'}).call(document.getElementById("timeline-select"))', context);
  await new Promise(setImmediate);
  assert.ok(urls.includes('/api/status?logs=paged&start='+(now-6*3600000)+'&end='+now));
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
});
