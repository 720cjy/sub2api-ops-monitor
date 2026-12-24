'use strict';

const $ = id => document.getElementById(id);
const fmt = n => Number.isFinite(n) ? n.toLocaleString('en-US') : '—';
const money = n => n == null ? '—' : '$' + n.toFixed(4);
const compact = n => {
  for (const [divisor, suffix] of [[1e12, 'T'], [1e9, 'B'], [1e6, 'M'], [1e3, 'K']]) {
    if (n >= divisor) return (n / divisor).toFixed(2) + suffix;
  }
  return fmt(n);
};
const ratio = (price, cost) => price !== '' && Number(price) >= 0 && cost > 0 ? (Number(price) / cost).toFixed(4) + 'x' : '—';
const today = () => new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 10);
const colors = ['#4185ee', '#18ac91', '#f2a621', '#9368d5', '#ec6464', '#38accf', '#dc78ba', '#92af54'];
const metrics = ['requests', 'input_tokens', 'output_tokens', 'cache_creation_tokens', 'cache_read_tokens',
  'total_tokens', 'cost', 'actual_cost'];

let range = {range: 'today'};
let scope = {mode: 'all', ids: [], title: '全部账号'};
let catalog;
let draft;
let current;
let pending;
const prices = new Map();

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function waitForRead(seconds, signal) {
  return new Promise((resolve, reject) => {
    const cancel = () => {
      clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', cancel);
      resolve();
    }, seconds * 1000);
    signal.addEventListener('abort', cancel, {once: true});
  });
}

async function get(url, signal) {
  for (let attempt = 0; ; attempt++) {
    const response = await fetch(url, {signal, cache: 'no-store'});
    const data = await response.json();
    if (response.ok) return data;
    if (response.status !== 429 || !signal || attempt >= 3 || !Number.isInteger(data.retry_after)) {
      throw new Error(data.error || '查询失败，请重试');
    }
    signal.throwIfAborted();
    const seconds = Math.min(60, Math.max(1, data.retry_after));
    $('status').textContent = '查询繁忙，' + seconds + ' 秒后自动重试';
    await waitForRead(seconds, signal);
    signal.throwIfAborted();
    $('status').textContent = '正在重试…';
  }
}

function closeMenus() {
  for (const id of ['range', 'scope']) {
    $(id).setAttribute('aria-expanded', 'false');
    $(id + '-menu').hidden = true;
  }
}

function toggleMenu(id) {
  const popup = $(id + '-menu');
  const open = popup.hidden;
  closeMenus();
  if (!open) return;
  $(id).setAttribute('aria-expanded', 'true');
  popup.hidden = false;
  if (window.innerWidth > 780) {
    popup.style.removeProperty('--popup-left');
    const overflow = popup.getBoundingClientRect().right + 20 - window.innerWidth;
    if (overflow > 0) popup.style.setProperty('--popup-left', -overflow + 'px');
  }
  if (id === 'range') {
    for (const field of ['start', 'end']) {
      $(field).max = today();
      $(field).value = range[field] || current?.[field].slice(0, 10) || today();
    }
    $('end').min = $('start').value;
  } else {
    $('search').value = '';
    $('mode').value = scope.mode;
    draft = new Set(scope.ids);
    renderChoices();
  }
}

function changeRange(next, label) {
  range = next;
  $('range-label').textContent = label;
  for (const button of document.querySelectorAll('[data-range]')) {
    button.setAttribute('aria-pressed', String(button.dataset.range === next.range));
  }
  $('unit').value = ['today', 'yesterday', '24h'].includes(next.range) || next.start && next.start === next.end ? 'hour' : 'day';
  closeMenus();
  load();
}

function members(mode, ids, directory = catalog) {
  const selected = new Set(ids);
  if (mode === 'all') return [];
  if (mode === 'accounts') return directory.accounts.filter(a => selected.has(a.id));
  const unique = new Set(directory.groups.filter(g => selected.has(g.id)).flatMap(g => g.members));
  return directory.accounts.filter(a => unique.has(a.id));
}

async function renderChoices() {
  const mode = $('mode').value;
  $('selector').hidden = $('clear').hidden = mode === 'all';
  $('selection-error').textContent = '';
  $('apply').disabled = false;
  if (mode === 'all') return;
  if (!catalog) {
    $('choices').textContent = '正在读取账号目录…';
    $('apply').disabled = true;
    try {
      catalog = await get('/api/usage/catalog');
    } catch (error) {
      $('choices').textContent = error.message;
      return;
    }
    return renderChoices();
  }
  const words = $('search').value.normalize('NFKC').toLowerCase().split(/\s+/);
  const list = catalog[mode].filter(item => {
    const name = (item.name + ' #' + item.id).normalize('NFKC').toLowerCase();
    return words.every(word => name.includes(word));
  });
  $('choices').replaceChildren();
  if (!list.length) $('choices').textContent = '没有匹配的结果';
  for (const item of list) {
    const label = element('label');
    const input = element('input');
    input.type = 'checkbox';
    input.checked = draft.has(item.id);
    input.onchange = () => {
      if (input.checked) draft.add(item.id);
      else draft.delete(item.id);
      updateCount();
    };
    label.append(input, item.name + ' · #' + item.id);
    $('choices').append(label);
  }
  updateCount();
}

function selectionTitle(mode, ids, accounts) {
  if (mode === 'all') return '全部账号';
  if (mode === 'groups') return ids.length + ' 个分组 · ' + accounts.length + ' 个账号';
  return accounts.length === 1 ? accounts[0].name : accounts.length + ' 个账号';
}

function updateCount() {
  const mode = $('mode').value;
  const count = members(mode, draft).length;
  $('selected').textContent = mode === 'groups'
    ? '按当前分组成员去重，共 ' + count + ' 个账号' : '已选 ' + count + ' 个账号';
  $('apply').disabled = !count;
}

function addMetrics(target, source) {
  for (const field of metrics) target[field] = (target[field] || 0) + source[field];
}

function combine(reports) {
  const {start, end} = reports[0];
  const summary = {account_cost: 0};
  const trend = new Map();
  let duration = 0;
  for (const report of reports) {
    if (report.start !== start || report.end !== end) throw new Error('查询期间时间范围已更新，请重新查询');
    const row = report.summary;
    addMetrics(summary, row);
    if (row.account_cost == null) summary.account_cost = null;
    else if (summary.account_cost != null) summary.account_cost += row.account_cost;
    duration += row.average_duration_ms * row.requests;
    for (const point of report.trend || []) {
      if (!trend.has(point.date)) trend.set(point.date, {date: point.date});
      addMetrics(trend.get(point.date), point);
    }
  }
  summary.average_duration_ms = summary.requests ? duration / summary.requests : 0;
  const warning = reports.find(r => r.warning)?.warning;
  return {start, end, summary, accounts: reports.map(r => ({...r.summary, ...r.account})),
    warning, trend: warning ? null : [...trend.values()].sort((a, b) => a.date.localeCompare(b.date))};
}

async function load() {
  pending?.abort();
  const request = new AbortController();
  pending = request;
  const query = new URLSearchParams({...range, granularity: $('unit').value});
  $('refresh').textContent = '取消查询';
  $('status').textContent = '查询中…';
  $('notice').textContent = '';
  $('content').hidden = true;
  $('export').disabled = true;
  $('scope-label').textContent = scope.title;
  $('period').textContent = $('range-label').textContent + ' · 北京时间';
  current = null;
  renderMetrics(null);
  try {
    let result;
    const reports = [];
    const {mode, ids} = scope;
    const rolling = query.get('range') === '24h';
    if (mode !== 'all') {
      const updated = await get('/api/usage/catalog', request.signal);
      if (request.signal.aborted) return;
      catalog = updated;
      const available = new Set(catalog[mode].map(row => row.id));
      if (ids.some(id => !available.has(id))) throw new Error('账号或分组已变动，请重新选择查询范围');
    }
    const accounts = members(mode, ids);
    if (mode !== 'all' && !accounts.length) throw new Error('没有可查询的账号，请重新选择查询范围');
    if (mode !== 'all') {
      scope.title = selectionTitle(mode, ids, accounts);
      $('scope-label').textContent = $('scope-title').textContent = scope.title;
    }
    if (mode === 'all' || rolling) {
      if (accounts.length) query.set('account_id', accounts.map(a => a.id).join(','));
      result = await get('/api/usage?' + query, request.signal);
    } else {
      // Serial requests keep large account selections cancellable and avoid a burst of admin reads.
      for (const account of accounts) {
        if (request.signal.aborted) return;
        $('status').textContent = '查询账号 ' + (reports.length + 1) + ' / ' + accounts.length;
        query.set('account_id', account.id);
        const data = await get('/api/usage?' + query, request.signal);
        reports.push({...data, account});
      }
    }
    if (request.signal.aborted) return;
    if (mode === 'groups' || (!rolling && accounts.length > 1)) {
      const updated = await get('/api/usage/catalog', request.signal);
      if (request.signal.aborted) return;
      const available = new Set(updated[mode].map(row => row.id));
      const used = new Set(accounts.map(account => account.id));
      const latest = new Set(members(mode, ids, updated).map(account => account.id));
      if (ids.some(id => !available.has(id)) || latest.size !== used.size || [...latest].some(id => !used.has(id))) {
        throw new Error('查询期间账号或分组成员已变化，请刷新后重新查询');
      }
      catalog = updated;
    }
    if (reports.length) result = combine(reports);
    current = result;
    render(result);
    $('status').textContent = '已更新 · ' + new Date().toLocaleTimeString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false});
  } catch (error) {
    if (request.signal.aborted) return;
    $('notice').setAttribute('role', 'alert');
    $('notice').textContent = error.message || '暂时无法查询用量';
    $('status').textContent = '查询失败';
  } finally {
    if (pending === request) {
      pending = null;
      $('refresh').textContent = '刷新数据';
      if (request.signal.aborted) $('status').textContent = '已取消查询';
    }
  }
}

function renderMetrics(data) {
  $('requests').textContent = data ? fmt(data.requests) : '—';
  $('tokens').textContent = data ? compact(data.total_tokens) : '—';
  $('tokens').title = data ? fmt(data.total_tokens) : '';
  $('io').textContent = data ? '输入 ' + compact(data.input_tokens) + ' / 输出 ' + compact(data.output_tokens) : '输入 — / 输出 —';
  const hasCache = Number.isFinite(data?.cache_creation_tokens) && Number.isFinite(data?.cache_read_tokens);
  $('cache').textContent = hasCache ? '缓存 ' + compact(data.cache_creation_tokens + data.cache_read_tokens) : '缓存 —';
  $('cache').title = hasCache ? '缓存写入 ' + fmt(data.cache_creation_tokens) + ' · 缓存读取 ' + fmt(data.cache_read_tokens) : '';
  $('actual').textContent = money(data?.actual_cost);
  $('cost').textContent = '成本 ' + money(data?.account_cost);
  $('standard').textContent = '标准 ' + money(data?.cost);
  const ms = data?.average_duration_ms;
  $('duration').textContent = !data?.requests || ms == null ? '—' : ms < 1000 ? Math.round(ms) + ' ms' : (ms / 1000).toFixed(2) + ' s';
}

function distribution(section, rows) {
  const target = $(section).querySelector('.breakdown');
  const heading = $(section).querySelector('.between');
  heading.querySelector('.toggle')?.remove();
  const toggle = element('div', null, 'toggle');
  heading.append(toggle);
  function draw(field) {
    for (const button of toggle.children) button.setAttribute('aria-pressed', String(button.dataset.field === field));
    const sorted = [...rows].sort((a, b) => b[field] - a[field]);
    const total = sorted.reduce((sum, row) => sum + row[field], 0);
    target.replaceChildren();
    if (!sorted.length) {
      target.append(element('p', '所选时段暂无用量', 'muted'));
      return;
    }
    const ring = element('div', null, 'ring');
    ring.setAttribute('aria-hidden', 'true');
    let offset = 0;
    const segments = [];
    const table = element('table');
    const head = table.createTHead().insertRow();
    for (const label of [section === 'models' ? '模型' : '分组', '请求', 'Token', '实际消费']) head.append(element('th', label));
    const body = table.createTBody();
    for (const [i, row] of sorted.entries()) {
      const color = colors[i % colors.length];
      const size = total ? row[field] / total * 100 : 0;
      if (size) segments.push(color + ' ' + offset + '% ' + (offset + size) + '%');
      offset += size;
      const tr = body.insertRow();
      const name = tr.insertCell();
      const key = element('span', null, 'key');
      key.style.background = color;
      name.append(key, row.name);
      tr.title = row.name + ' · ' + size.toFixed(2) + '%';
      tr.insertCell().textContent = fmt(row.requests);
      const tokens = tr.insertCell();
      tokens.textContent = compact(row.total_tokens);
      tokens.title = fmt(row.total_tokens);
      const cost = tr.insertCell();
      cost.textContent = '$' + row.actual_cost.toFixed(2);
      cost.title = money(row.actual_cost);
      cost.style.color = 'var(--hub-success)';
    }
    ring.style.background = total ? 'conic-gradient(' + segments.join(',') + ')' : 'var(--hub-line)';
    const scroll = element('div', null, 'scroll');
    scroll.append(table);
    target.append(ring, scroll);
  }
  for (const [field, label] of [['total_tokens', '按 Token'], ['actual_cost', '按实际消费']]) {
    const button = element('button', label);
    button.dataset.field = field;
    button.onclick = () => draw(field);
    toggle.append(button);
  }
  draw('total_tokens');
}

function trendRows(report, unit) {
  const slots = new Map(report.trend.map(point => [point.date, point]));
  const hour = unit === 'hour';
  const step = hour ? 3600000 : 86400000;
  // Use UTC as a calendar grid for the time labels already expressed in Beijing time.
  const parse = stamp => Date.parse(stamp.slice(0, hour ? 13 : 10) + (hour && stamp.length > 10 ? ':00Z' : 'T00:00Z'));
  const start = parse(report.start);
  const calendarEnd = report.end === today() ? new Date(Date.now() + 8 * 3600000).toISOString() : report.end;
  // The rolling window ends just before the sync cursor. An exact hour/day
  // boundary must not add an empty future bucket to the chart or workbook.
  const exactBoundary = report.end.length > 10 &&
    (hour ? report.end.slice(13, 19) === ':00:00' : report.end.slice(11, 19) === '00:00:00');
  const end = parse(calendarEnd) + (hour && calendarEnd.length === 10 ? 23 * step : 0) - (exactBoundary ? step : 0);
  const rows = [];
  for (let stamp = start; stamp <= end; stamp += step) {
    const date = new Date(stamp).toISOString().slice(0, hour ? 16 : 10).replace('T', ' ');
    rows.push(slots.get(date) || {date, ...Object.fromEntries(metrics.map(key => [key, 0]))});
  }
  return rows;
}

function renderTrend(rows) {
  $('bars').replaceChildren();
  $('details').replaceChildren();
  $('highlight').textContent = '';
  const hourly = $('unit').value === 'hour';
  $('detail-label').textContent = hourly ? '每小时明细' : '每日明细';
  const max = Math.max(1, ...rows.map(r => r.total_tokens));
  for (const row of rows) {
    const bar = element('button', null, 'bar');
    const track = element('span', null, 'track');
    const fill = element('span', null, 'fill');
    fill.style.height = (row.total_tokens ? Math.max(1, row.total_tokens / max * 100) : 0) + '%';
    track.append(fill);
    bar.title = row.date + ' · ' + fmt(row.total_tokens) + ' Token · ' + fmt(row.requests) + ' 次请求';
    bar.setAttribute('aria-label', bar.title);
    bar.onmouseenter = bar.onfocus = bar.onclick = () => { $('highlight').textContent = bar.title; };
    bar.append(track, hourly ? row.date.slice(11) : row.date.slice(5));
    $('bars').append(bar);
    const tr = $('details').insertRow();
    for (const value of [row.date, ...metrics.map(key => key.endsWith('cost') ? money(row[key]) : fmt(row[key]))]) {
      tr.insertCell().textContent = value;
    }
  }
}

function splitPrice(raw, count) {
  if (raw === '') return Array(count).fill('');
  const cents = Math.round(Number(raw) * 100);
  return Array.from({length: count}, (_, i) => ((Math.floor(cents / count) + (i < cents % count ? 1 : 0)) / 100).toFixed(2));
}

function renderCalculator(accounts) {
  $('members').replaceChildren();
  $('price').value = '';
  const inputs = [];
  function calculate() {
    const basis = $('basis').value;
    const cost = current.summary[basis];
    $('calculation').textContent = '所选金额 ' + money(cost) + ' · 总倍率';
    $('ratio').textContent = ratio($('price').value, cost);
    for (const {row, input, amount, factor} of inputs) {
      if (input.validity.valid) prices.set(row.id, input.value);
      amount.textContent = money(row[basis]);
      factor.textContent = ratio(input.value, row[basis]);
    }
    $('export').disabled = !$('price').validity.valid || inputs.some(item => !item.input.validity.valid);
  }
  for (const row of accounts) {
    const tr = $('members').insertRow();
    for (const value of [row.name + ' · #' + row.id, fmt(row.requests), fmt(row.total_tokens)]) tr.insertCell().textContent = value;
    const amount = tr.insertCell();
    const input = element('input');
    Object.assign(input, {type: 'number', min: '0', step: '0.01', placeholder: '购买价'});
    input.value = prices.get(row.id) || '';
    input.setAttribute('aria-label', row.name + ' 购买价');
    tr.insertCell().append(input);
    inputs.push({row, input, amount, factor: tr.insertCell()});
    input.oninput = updateTotal;
  }
  function updateTotal() {
    const total = inputs.reduce((sum, item) => sum + Math.round(Number(item.input.value) * 100), 0);
    $('price').value = inputs.some(item => item.input.value === '' || !item.input.validity.valid) ? '' : (total / 100).toFixed(2);
    calculate();
  }
  $('price').oninput = () => {
    const shares = splitPrice($('price').value, inputs.length);
    inputs.forEach(({input}, index) => { input.value = shares[index]; });
    calculate();
  };
  $('basis').onchange = calculate;
  updateTotal();
}

function render(report) {
  const label = stamp => stamp.slice(0, 19).replace('T', ' ');
  $('period').textContent = (report.start === report.end ? report.start : label(report.start) + ' 至 ' + label(report.end)) + ' · 北京时间';
  renderMetrics(report.summary);
  $('notice').setAttribute('role', 'status');
  const mismatched = report.trend && ['requests', 'total_tokens'].some(key =>
    report.trend.reduce((sum, row) => sum + row[key], 0) !== report.summary[key]);
  report.note = report.warning || (mismatched ? '主站趋势与汇总有差异，请以顶部统计卡为准。' : '');
  $('notice').textContent = report.note;
  $('distributions').hidden = !report.models;
  if (report.models) {
    distribution('models', report.models);
    distribution('groups', report.groups);
  }
  $('price-panel').hidden = !report.accounts;
  if (report.accounts) renderCalculator(report.accounts);
  $('trend').hidden = !report.trend;
  if (report.trend) renderTrend(trendRows(report, $('unit').value));
  $('content').hidden = false;
}

function init() {
  for (const id of ['range', 'scope']) $(id).onclick = () => toggleMenu(id);
  document.addEventListener('click', event => { if (!event.target.closest('.picker')) closeMenus(); });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeMenus(); });
  for (const button of document.querySelectorAll('[data-range]')) {
    button.onclick = () => changeRange({range: button.dataset.range}, button.textContent);
  }
  $('start').onchange = () => { $('end').min = $('start').value; };
  $('custom').onsubmit = event => {
    event.preventDefault();
    changeRange({range: 'custom', start: $('start').value, end: $('end').value}, '自定义');
  };
  $('mode').onchange = $('clear').onclick = () => {
    $('search').value = '';
    draft.clear();
    renderChoices();
  };
  $('search').oninput = renderChoices;
  $('apply').onclick = () => {
    const mode = $('mode').value;
    const list = members(mode, draft);
    if (mode !== 'all' && !list.length) return;
    const ids = [...draft];
    const title = selectionTitle(mode, ids, list);
    scope = {mode, ids, title};
    $('scope-title').textContent = title;
    closeMenus();
    load();
  };
  $('unit').onchange = load;
  $('refresh').onclick = () => pending ? pending.abort() : load();
  $('export').onclick = exportReport;
  load();
}

// A small, uncompressed XLSX keeps prices in the browser and requires no
// spreadsheet runtime on the server. Text cells are always explicit strings.
function workbook(sheets) {
  const encoder = new TextEncoder();
  const xml = value => String(value).replace(/[\x00-\x08\x0b\x0c\x0e-\x1f]/g, '')
    .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
  const office = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships';
  const main = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main';
  const types = 'application/vnd.openxmlformats-officedocument.spreadsheetml.';
  const rels = text => '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + text + '</Relationships>';
  const files = {'_rels/.rels': rels('<Relationship Id="rId1" Type="' + office + '/officeDocument" Target="xl/workbook.xml"/>')};
  let names = '', links = '', overrides = '';
  sheets.forEach(([title, rows], index) => {
    const id = index + 1;
    const path = 'worksheets/sheet' + id + '.xml';
    names += '<sheet name="' + xml(title) + '" sheetId="' + id + '" r:id="rId' + id + '"/>';
    links += '<Relationship Id="rId' + id + '" Type="' + office + '/worksheet" Target="' + path + '"/>';
    overrides += '<Override PartName="/xl/' + path + '" ContentType="' + types + 'worksheet+xml"/>';
    const cell = value => Number.isFinite(value) ? '<c><v>' + value + '</v></c>' :
      '<c t="inlineStr"><is><t>' + xml(value ?? '') + '</t></is></c>';
    files['xl/' + path] = '<worksheet xmlns="' + main + '"><cols><col min="1" max="1" width="32" customWidth="1"/>' +
      '<col min="2" max="16" width="18" customWidth="1"/></cols><sheetData>' +
      rows.map(row => '<row>' + row.map(cell).join('') + '</row>').join('') + '</sheetData></worksheet>';
  });
  files['xl/workbook.xml'] = '<workbook xmlns="' + main + '" xmlns:r="' + office + '"><sheets>' + names + '</sheets></workbook>';
  files['xl/_rels/workbook.xml.rels'] = rels(links);
  files['[Content_Types].xml'] = '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
    '<Override PartName="/xl/workbook.xml" ContentType="' + types + 'sheet.main+xml"/>' + overrides + '</Types>';

  const short = n => [n & 255, n >>> 8 & 255];
  const long = n => [...short(n), ...short(n >>> 16)];
  const content = [], directory = [];
  let size = 0;
  for (const [name, value] of Object.entries(files)) {
    const bytes = encoder.encode(value), path = encoder.encode(name);
    let crc = -1;
    for (const byte of bytes) {
      crc ^= byte;
      for (let i = 0; i < 8; i++) crc = crc >>> 1 ^ (crc & 1 ? 0xedb88320 : 0);
    }
    const common = [20,0, 0,0, 0,0, 0,0, 33,0, ...long(~crc), ...long(bytes.length), ...long(bytes.length), ...short(path.length), 0,0];
    const local = new Uint8Array([80,75,3,4, ...common, ...path]);
    content.push(local, bytes);
    directory.push(80,75,1,2, 20,0, ...common, 0,0, 0,0, 0,0, 0,0,0,0, ...long(size), ...path);
    size += local.length + bytes.length;
  }
  const count = Object.keys(files).length;
  const end = [80,75,5,6, 0,0,0,0, ...short(count), ...short(count), ...long(directory.length), ...long(size), 0,0];
  return new Blob([...content, new Uint8Array(directory), new Uint8Array(end)], {type: types + 'sheet'});
}

function exportReport() {
  if (!current) return;
  const columns = ['请求数', '输入', '输出', '缓存写入', '缓存读取', '总 Token', '标准金额 $', '实际扣费 $'];
  const values = row => metrics.map(key => row[key]);
  const basis = $('basis').value;
  function entry(name, row, raw) {
    return [name, ...values(row), row.account_cost, raw === '' ? '' : Number(raw),
      raw !== '' && row[basis] > 0 ? Number(raw) / row[basis] : ''];
  }
  const priceInputs = $('members').querySelectorAll('input');
  const rows = [[scope.title, current.start, current.end, '北京时间', '倍率口径', $('basis').selectedOptions[0].textContent],
    ['账号', ...columns, '账号成本 $', '购买价 ¥', '倍率'],
    ...current.accounts.map((row, i) => entry(row.name + ' #' + row.id, row, priceInputs[i].value)),
    entry('合计', current.summary, $('price').value)];
  if (current.note) rows.push(['提示', current.note]);
  const sheets = [['汇总', rows]];
  if (current.trend) sheets.push(['用量明细', [['时间', ...columns],
    ...trendRows(current, $('unit').value).map(row => [row.date, ...values(row)])]]);
  const url = URL.createObjectURL(workbook(sheets));
  const link = element('a');
  link.href = url;
  link.download = '账号用量-' + current.start.slice(0, 10) + '-' + current.end.slice(0, 10) + '.xlsx';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

init();
