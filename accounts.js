'use strict';

let accounts=[], updated="", warning="", cacheSampled="";
let schedulingEnabled = false, resetCardsEnabled = false;
const schedulePending = new Set();
const scheduleUncertain = new Map();
const cardLookups = new Map();
let overloadSampled = '', overloadPending = false, overloadEnabled = false;
const el = id => document.getElementById(id);
function esc(value){return String(value??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));}
function daysLeft(a){const n=Date.parse(a.expires_at||'');return Number.isFinite(n)?(n-Date.now())/86400000:null;}
function proxyDaysLeft(a){const n=Date.parse(a.proxy_expires_at||'');return Number.isFinite(n)?(n-Date.now())/86400000:null;}
function proxyExpiring(account) {
  const days = proxyDaysLeft(account);
  return Boolean(account.proxy_name && days !== null && days <= 3);
}
function quotaAlmostUsed(account) { return Number.isFinite(account.used_7d_percent) && account.used_7d_percent >= 90; }
function expiring(a){const n=daysLeft(a);return n!==null&&n<=3;}
function remaining(a){const n=proxyDaysLeft(a);return n===null?'IP 剩余时间未知':n<0?'IP 已过期':n<1?'IP 不足 1 天':'IP 剩余 '+Math.ceil(n)+' 天';}
function expiry(a){const n=Date.parse(a.expires_at||'');return Number.isFinite(n)?new Date(n).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}):'未提供';}
const sampleFormatter = new Intl.DateTimeFormat('zh-CN', {
  year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit',
  minute:'2-digit', second:'2-digit', hourCycle:'h23'
});
function quotaCell(account) {
  const used = account.used_7d_percent;
  if (!Number.isFinite(used)) return '<span class="muted">未提供</span>';
  const fill = Math.max(0, Math.min(100, used));
  const reset = Date.parse(account.quota_7d_resets_at);
  const sample = Date.parse(account.quota_7d_sampled_at);
  let remaining = '';
  if (Number.isFinite(reset)) {
    const seconds = (reset - Date.now()) / 1000;
    const hours = Math.floor(seconds / 3600);
    const countdown = seconds <= 0 ? '已到重置时间' :
      hours === 0 ? '<1h' : hours < 24 ? hours+'h' : Math.floor(hours/24)+'d '+hours%24+'h';
    remaining = '<span class="muted" title="距离额度重置">'+esc(countdown)+'</span>';
  }
  const sampled = Number.isFinite(sample)
    ? '<small class="quota-sample">额度采样时间：'+esc(sampleFormatter.format(sample))+'</small>' : '';
  return '<div class="quota-main'+(quotaAlmostUsed(account)?' quota-high':'')+'"><span class="quota-window">7d</span>'+
    '<span class="quota-meter" aria-hidden="true"><span style="width:'+fill+'%"></span></span>'+
    '<span class="quota-percent">'+used+'%</span>'+remaining+'</div>'+sampled;
}

function cardBlocked(state) {
  return Boolean(state?.waitingFor || ['pending', 'unknown'].includes(state?.operation?.outcome));
}

function cardReceipt(operation) {
  if (!operation) return '';
  const labels = {pending:'用卡处理中', unknown:'用卡结果待确认，请核对主站用卡记录',
    confirmed:'已使用 1 张重置卡', rejected:'用卡已被拒绝', acknowledged:'已人工核对主站用卡记录'};
  if (!Object.hasOwn(labels, operation.outcome)) return '';
  const label = operation.error || labels[operation.outcome];
  const at = Date.parse(operation.updated_at);
  return label+(Number.isFinite(at) ? ' · '+sampleFormatter.format(at) : '')+
    (operation.warning ? ' · '+operation.warning : '');
}

function resetCardControl(account) {
  if (!account.reset_cards_supported || !Number.isSafeInteger(account.id) || account.id <= 0) return '';
  const state = cardLookups.get(account.id);
  const useUnavailable = account.reset_card_shadow ? '影子账号共享母账号额度，请选择母账号用卡' :
    !resetCardsEnabled ? '当前用卡操作不可用或未获授权' : '';
  return '<div class="reset-cards"><button type="button" data-card-action="use" data-account="'+account.id+
    '" aria-label="为'+esc(account.name)+'使用重置卡"'+
    (useUnavailable ? ' disabled title="'+useUnavailable+'"' : '')+
    ' aria-disabled="'+Boolean(useUnavailable || state?.pending || cardBlocked(state))+'">使用重置卡</button>'+
    '<button type="button" data-card-action="query" data-account="'+account.id+'" aria-label="'+esc(account.name)+
    ' 的重置卡查询" aria-disabled="'+Boolean(state?.pending)+'">重置卡查询</button>'+
    '<button type="button" data-card-action="acknowledge" data-account="'+account.id+'"'+
    (resetCardsEnabled && state?.operation?.outcome === 'unknown' && !state?.pending ? '' : ' hidden')+'>已核对主站用卡记录</button>'+
    '<output>'+esc([state?.message, cardReceipt(state?.operation)].filter(Boolean).join(' · '))+'</output></div>';
}

function showCardState(id, state) {
  if (cardLookups.get(id) !== state) return;
  const button = el('rows').querySelector('[data-card-action="use"][data-account="'+id+'"]');
  if (!button) return;
  button.setAttribute('aria-disabled', String(button.disabled || state.pending || cardBlocked(state)));
  const group = button.closest('.reset-cards');
  group.querySelector('[data-card-action="query"]').setAttribute('aria-disabled', String(state.pending));
  group.querySelector('[data-card-action="acknowledge"]').hidden =
    !resetCardsEnabled || state.pending || state.operation?.outcome !== 'unknown';
  group.querySelector('output').textContent = [state.message, cardReceipt(state.operation)].filter(Boolean).join(' · ');
}
function cardCount(result) {
  const count = result.available_count;
  if (count !== null && (!Number.isSafeInteger(count) || count < 0)) throw Error('上游返回的卡数无效');
  return count;
}

function cardSummary(result) {
  const count = cardCount(result);
  const cached = result.source === 'cached';
  const sampled = Date.parse(result.sampled_at);
  const checked = Date.parse(result.checked_at);
  let summary = count === null ? (cached ? '暂无缓存卡数' : '当前卡数未知') :
    (cached ? '缓存记录 ' : '可用 ')+count+' 张';
  if (Number.isFinite(sampled)) summary += ' · 采样于 '+sampleFormatter.format(sampled);
  else if (cached && count !== null) summary += ' · 采样时间未知';
  else if (!cached && Number.isFinite(checked)) summary += ' · 查询于 '+sampleFormatter.format(checked);
  return summary;
}

async function cardRequest(id, suffix, options = {}) {
  const response = await fetch('/api/accounts/'+id+'/reset-cards'+suffix, {
    cache:'no-store', redirect:'manual', signal:AbortSignal.timeout(options.method === 'POST' ? 90000 : 60000),
    ...options
  });
  if (response.type === 'opaqueredirect' || response.status === 401) {
    discardSnapshot('访问已失效。请重新登录后核对操作记录');
    throw Error('访问已失效');
  }
  if (response.status === 403) await refreshAccounts();
  const result = await response.json();
  return {response, result};
}

function recordOperation(state, operation) {
  if (!operation || !/^[0-9a-f]{32}$/.test(operation.id) || !cardReceipt(operation)) return;
  if (state.waitingFor === operation.id) state.waitingFor = null;
  // A slower list request can return after a POST. Ledger order is independent of the clock.
  const previous = state.operation;
  if (previous && previous.seq > operation.seq) return;
  if (previous?.id === operation.id) {
    if (previous.outcome !== 'pending' && operation.outcome === 'pending') return;
    if (previous.outcome === 'acknowledged' && operation.outcome === 'unknown') return;
  }
  state.operation = operation;
}

async function refreshReceipt(id, state) {
  const operationId = state.waitingFor || state.operation?.id;
  if (!operationId) return;
  const {response, result} = await cardRequest(id, '/operations/'+operationId);
  if (response.status === 404) return '尚无本次提交的回执，请稍后查询，或核对主站记录后重新载入页面';
  if (!response.ok) throw Error(result.error || '暂时无法核对用卡记录');
  recordOperation(state, result.operation);
}

async function postCard(id, body, state) {
  const {response, result} = await cardRequest(id, '/use', {
    method:'POST', headers:{'Content-Type':'application/json', 'X-Ops-Token':writeToken},
    body:JSON.stringify(body)
  });
  recordOperation(state, result.operation);
  if (!response.ok) {
    if (result.outcome === 'rejected') state.waitingFor = null;
    throw Error(result.error || '用卡操作未获确认');
  }
  if (!result.operation) throw Error('暂未取得用卡回执，请查询核对');
  return result;
}

el('rows').addEventListener('click', async event => {
  const button = event.target.closest('button[data-card-action]');
  if (!button || button.disabled || button.getAttribute('aria-disabled') === 'true') return;
  const id = Number(button.dataset.account);
  const action = button.dataset.cardAction;
  const account = accounts.find(row => row.id === id);
  const state = cardLookups.get(id) || {};
  if (!account?.reset_cards_supported || state.pending || (action !== 'query' && !resetCardsEnabled)) return;
  if (action === 'use' && (account.reset_card_shadow || cardBlocked(state))) return;
  state.pending = true;
  state.message = '正在核对…';
  cardLookups.set(id, state);
  showCardState(id, state);
  try {
    if (action === 'acknowledge') {
      const operationId = state.operation?.id;
      if (state.operation?.outcome !== 'unknown' ||
          !confirm('已在主站核对「'+account.name+'」的本次用卡记录？确认后允许另行用卡。')) {
        state.message = '';
        return;
      }
      await postCard(id, {acknowledge_operation_id:operationId}, state);
      state.message = '';
      return;
    }
    const receiptNote = action === 'query' && cardBlocked(state) ? await refreshReceipt(id, state) : '';
    const prepare = action === 'use';
    const {response, result} = await cardRequest(id, prepare ? '?prepare=1' : '', {
      headers:prepare ? {'X-Ops-Token':writeToken} : {}
    });
    if (cardLookups.get(id) !== state) return;
    recordOperation(state, result.operation);
    if (!response.ok) throw Error(result.error || '查询失败');
    state.message = [cardSummary(result), receiptNote].filter(Boolean).join(' · ');
    if (!prepare || !resetCardsEnabled || cardBlocked(state)) return;
    if (!result.use_token || !/^[0-9a-f]{32}$/.test(result.operation_id)) {
      state.message = result.available_count === 0 && result.source === 'live'
        ? '当前可用 0 张，无法使用重置卡' : '暂时无法使用重置卡，请检查写入权限';
      return;
    }
    if (!confirm('确定要为账号「'+account.name+'」使用 1 张重置卡？确认后将立即提交消费。')) return;
    state.waitingFor = result.operation_id;
    state.message = '正在提交用卡…';
    showCardState(id, state);
    const used = await postCard(id, {use_token:result.use_token}, state);
    state.message = Number.isSafeInteger(used.available_count) ? '剩余 '+used.available_count+' 张' : '';
  } catch (error) {
    state.message = state.waitingFor && action === 'use' ? '暂未取得回执，请点击重置卡查询核对' :
      error instanceof TypeError || error instanceof SyntaxError ? '连接失败，请查询最新记录' :
      error.message === state.operation?.error ? '' : error.message;
  } finally {
    state.pending = false;
    showCardState(id, state);
  }
});

const monitorRefreshInterval = 60 * 60 * 1000;
const problemLabels = { error: '异常', limited: '限流', stopped: '调度停止' };
const problemOrder = ['error', 'limited', 'stopped'];
const statusFilter = el('status-filter');
const statuses = new Map(Array.from(statusFilter.options, option => [option.value, option.text]));
const statusLinks = document.querySelectorAll('[data-status-jump]');
const quickFilters = document.querySelectorAll('[data-quick-filter]');

function priority(account) {
  const index = problemOrder.indexOf(account.status_category);
  if (index >= 0) return index;
  return expiring(account) ? 3 : 4;
}

function byPriority(a, b) {
  return priority(a) - priority(b)
    || Number(expiring(b)) - Number(expiring(a))
    || a.name.localeCompare(b.name, 'zh-CN');
}

function matchesStatus(account, status) {
  if (!status) return true;
  if (status === 'problem') return priority(account) < 4;
  if (status === 'expiring') return expiring(account);
  if (status === 'quota-high') return quotaAlmostUsed(account);
  if (status === 'proxy-expiring') return proxyExpiring(account);
  return account.status_category === status;
}

function statusPill(category, label) {
  return '<span class="pill '+esc(category)+'">'+esc(label)+'</span>';
}

function renderProblems() {
  const problems = accounts.filter(a => matchesStatus(a, 'problem')).sort(byPriority);
  el('problem-count').textContent = problems.length ? problems.length+' 个账号需关注' : '暂无问题账号';
  const list = el('problem-accounts');
  list.hidden = !problems.length;
  list.innerHTML = problems.slice(0, 5).map(account => {
    const category = account.status_category;
    const status = problemLabels[category] ? statusPill(category, problemLabels[category]) : '';
    const expiration = expiring(account)
      ? statusPill('expiring', daysLeft(account) <= 0 ? '已到期' : '三天内到期') : '';
    return '<li><strong>'+esc(account.name)+'</strong>'+status+expiration+'</li>';
  }).join('');
}

const tokenFormatter = new Intl.NumberFormat('zh-CN');
function coloredRate(rate, tone) {
  return '<strong class="rate-'+tone+'">'+rate.toFixed(1)+'%</strong>';
}

function cacheRateCell(account) {
  const rate = account.cache_hit_rate_1h;
  const sample = account.cache_sample_1h;
  let reason = '统计未取得';
  if (sample?.requests === 0) reason = '无请求';
  else if (sample?.input_tokens === 0) reason = '无输入 token';
  const stats = sample
    ? '近 1 小时：'+tokenFormatter.format(sample.requests)+' 次请求 · 输入 '+tokenFormatter.format(sample.input_tokens)+
      ' token · 缓存读取 '+tokenFormatter.format(sample.cache_read_tokens)+' token'
    : Number.isFinite(rate) ? '样本量待同步' : reason;
  const sampledAt = Date.parse(cacheSampled);
  const timestamp = Number.isFinite(sampledAt) ? ' · 截至 '+sampleFormatter.format(sampledAt) : '';
  const tone = rate >= 80 ? 'good' : rate >= 50 ? 'warn' : 'poor';
  const label = Number.isFinite(rate) ? coloredRate(rate, tone) : '<span class="muted">'+reason+'</span>';
  return '<span title="'+esc(stats+timestamp)+'">'+label+'<span class="rate-sr-only"> '+esc(stats)+'</span></span>';
}

function overloadRateCell(account) {
  if (!overloadEnabled) return '<span class="muted">未启用</span>';
  const rate = account.overload_503_rate_24h;
  const sample = account.overload_503_sample_24h;
  if (!sample) return '<span class="muted">'+(overloadPending ? '采集中…' : '统计未取得')+'</span>';
  const end = Date.parse(overloadSampled);
  const timestamp = Number.isFinite(end) ? ' · 截至 '+sampleFormatter.format(end) : '';
  if (sample.requests === 0) return '<span class="muted" title="'+esc('近 24 小时，该账号没有已记录的上游尝试'+timestamp)+'">无尝试</span>';
  if (!Number.isFinite(rate)) return '<span class="muted">统计未取得</span>';
  const counts = '近 24 小时 · 过载 503 '+tokenFormatter.format(sample.overloaded)+' 次 ÷ 上游尝试 '+tokenFormatter.format(sample.requests)+' 次（含重试）'+timestamp;
  const tone = rate < 1 ? 'good' : rate < 5 ? 'warn' : 'poor';
  return '<span title="'+esc(counts)+'">'+coloredRate(rate, tone)+'<span class="rate-sr-only"> '+esc(counts)+'</span></span>';
}

function markScheduleUnknown(account) {
  account.schedulable = null;
  account.status = '状态待确认';
  account.status_category = 'error';
  account.healthy = false;
}

function scheduleControl(account) {
  if (scheduleUncertain.has(account.id)) return '<small class="schedule-state">调度待核对</small>';
  if (!Number.isSafeInteger(account.id) || typeof account.schedulable !== 'boolean')
    return '<small class="schedule-state">调度状态未知</small>';
  const label = account.schedulable ? '调度已开' : '调度已关';
  const pending = schedulePending.has(account.id);
  return '<button type="button" role="switch" class="schedule-control" data-schedule="'+account.id+
    '" aria-checked="'+account.schedulable+'" aria-label="'+esc(account.name)+' 的账号调度"'+
    (pending ? ' disabled aria-busy="true"' : !schedulingEnabled ? ' disabled title="当前操作员的调度权限为只读"' : '')+
    '>'+(pending ? '更新中…' : label)+'</button>';
}

function scheduleNotice(text, error = false) {
  const note = el('schedule-notice');
  note.hidden = false;
  note.dataset.error = String(error);
  note.textContent = text;
}

el('rows').addEventListener('click', async event => {
  const button = event.target.closest('button[data-schedule]');
  if (!button || button.disabled || !schedulingEnabled) return;
  const id = Number(button.dataset.schedule);
  const account = accounts.find(row => row.id === id);
  if (!account || typeof account.schedulable !== 'boolean' || schedulePending.has(id) || scheduleUncertain.has(id)) return;
  const previous = account.schedulable;
  const desired = !previous;
  const action = desired ? '开启' : '暂停';
  if (!confirm('确认'+action+'账号「'+account.name+'」的调度？')) return;
  schedulePending.add(id);
  button.disabled = true;
  button.textContent = '更新中…';
  try {
    const response = await fetch('/api/accounts/'+id+'/schedulable', {
      method:'POST', cache:'no-store', redirect:'error', signal:AbortSignal.timeout(45000),
      headers:{'Content-Type':'application/json', 'X-Ops-Token':writeToken},
      body:JSON.stringify({schedulable:desired, expected:previous})
    });
    const result = await response.json();
    const verified = result.id === id && typeof result.schedulable === 'boolean';
    if (verified) {
      const current = accounts.find(row => row.id === id);
      if (current) {
        current.schedulable = result.schedulable;
        if (typeof result.status === 'string' && typeof result.status_category === 'string' && typeof result.healthy === 'boolean') {
          current.status = result.status;
          current.status_category = result.status_category;
          current.healthy = result.healthy;
        }
      }
    }
    if (response.status === 409 && verified) {
      scheduleNotice('账号「'+account.name+'」的调度已被更新，本次更改已取消。', true);
    } else if (response.status === 502 && verified) {
      scheduleNotice('账号「'+account.name+'」的更改未生效，上游已确认调度'+(result.schedulable?'开启':'暂停')+'。', true);
    } else if (response.status === 403 || (response.status === 502 && !Object.hasOwn(result, 'schedulable'))) {
      scheduleNotice(result.error || '服务器未执行此次调度更改。', true);
    } else {
      if (!response.ok || !verified || result.schedulable !== desired) throw Error('服务器未确认此次更改');
      scheduleNotice('已'+action+'账号「'+account.name+'」的调度。');
    }
  } catch {
    scheduleUncertain.set(id, updated);
    const current = accounts.find(row => row.id === id);
    if (current) markScheduleUnknown(current);
    scheduleNotice('未能确认账号「'+account.name+'」的调度更改，请核对最新状态。', true);
  } finally {
    if (inFlightRead) await inFlightRead;
    await refreshAccounts();
    schedulePending.delete(id);
    if (updated) {
      render();
      el('rows').querySelector('[data-schedule="'+id+'"]')?.focus({preventScroll:true});
    }
  }
});

function renderRow(account) {
  const noGroup = account.groups_scope === 'full' ? '未分组'
    : account.groups_scope === 'visible' ? '无可见分组' : '分组信息不可见';
  const groups = (account.groups || []).map(group => '<span class="group">'+esc(group)+'</span>').join('')
    || '<span class="muted">'+noGroup+'</span>';
  const proxyLabel = account.proxy_name || (account.proxy_state === 'not_configured' ? '未配置 IP' : '代理信息不可见');
  const proxyTime = account.proxy_name
    ? '<small class="remaining '+(proxyExpiring(account)?'danger':'')+'">'+esc(remaining(account))+'</small>' : '';
  return '<tr><td class="identity"><strong>'+esc(account.name)+'</strong><small>'+esc(account.email||'邮箱未提供')+
    '</small><small>IP：'+esc(proxyLabel)+'</small>'+proxyTime+'</td>'+
    '<td class="schedule-cell">'+scheduleControl(account)+'</td><td class="status-cell">'+statusPill(account.status_category||'error', account.status || '未知')+'</td><td><div class="groups">'+groups+
    '</div></td><td>'+quotaCell(account)+resetCardControl(account)+'</td><td class="expiry '+(expiring(account)?'danger':'')+'">'+esc(expiry(account))+
    '</td><td class="rate-column">'+cacheRateCell(account)+'</td><td class="rate-column">'+overloadRateCell(account)+'</td></tr>';
}

function render() {
  if (!updated) return;
  el('total').textContent = accounts.length;
  el('healthy').textContent = accounts.filter(a => a.healthy).length;
  for (const [id, status] of Object.entries({stopped:'stopped', abnormal:'error', limited:'limited', expiring:'expiring'})) {
    el(id).textContent = accounts.filter(account => matchesStatus(account, status)).length;
  }
  renderProblems();

  const groups = [...new Set(accounts.flatMap(a => a.groups || []))].sort((a, b) => a.localeCompare(b, 'zh-CN'));
  const groupFilter = el('group-filter');
  const selected = groupFilter.value;
  groupFilter.replaceChildren(new Option('全部分组', ''), ...groups.map(g => new Option(g, g)));
  groupFilter.value = groups.includes(selected) ? selected : '';

  const query = el('search').value.trim().toLowerCase();
  const group = groupFilter.value;
  const status = statusFilter.value;
  const shown = accounts.filter(account => (
    (!query || [account.name, account.email, account.proxy_name].join(' ').toLowerCase().includes(query))
    && (!group || (account.groups || []).includes(group))
    && matchesStatus(account, status)
  )).sort(byPriority);
  el('rows').innerHTML = shown.map(renderRow).join('')
    || '<tr><td colspan="8" class="empty">没有匹配的账号</td></tr>';
  el('meta').dataset.warning = String(Boolean(warning));
  el('meta').textContent = '显示 '+shown.length+' / '+accounts.length+' · 更新于 '+
    sampleFormatter.format(Date.parse(updated))+' · 每小时自动刷新'+(schedulingEnabled?'':' · 调度只读')+(warning?' · '+warning:'');
}

function syncStatus() {
  const status = statusFilter.value;
  el('account-list-title').textContent = status ? statuses.get(status) : '全部账号';
  for (const button of quickFilters) button.setAttribute('aria-pressed', String(button.dataset.quickFilter === status));
  for (const link of statusLinks) {
    if (link.dataset.statusJump === status) link.setAttribute('aria-current', 'location');
    else link.removeAttribute('aria-current');
  }
  if (updated) render();
}

function readStatus() {
  const status = new URL(location.href).searchParams.get('status');
  statusFilter.value = statuses.has(status) ? status : '';
  syncStatus();
}

for (const link of statusLinks) {
  link.addEventListener('click', event => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (location.href !== link.href) history.pushState(null, '', link.href);
    el('search').value = '';
    el('group-filter').value = '';
    readStatus();
    el('account-list-title').focus({preventScroll:true});
    el('account-list').scrollIntoView({block:'start'});
  });
}
window.addEventListener('popstate', readStatus);
statusFilter.onchange = () => {
  const url = new URL(location.href);
  if (statusFilter.value) url.searchParams.set('status', statusFilter.value);
  else url.searchParams.delete('status');
  history.replaceState(null, '', url);
  syncStatus();
};
for (const button of quickFilters) {
  button.onclick = () => {
    const status = button.dataset.quickFilter;
    statusFilter.value = statusFilter.value === status ? '' : status;
    statusFilter.onchange();
  };
}
readStatus();

const writeToken = document.querySelector('meta[name="ops-write-token"]').content;
const pollInterval = 10000;
const retryInterval = 60000;
const maxSnapshotAge = 24 * monitorRefreshInterval;
let expiresAt = 0;
let expiryTimer;
let timer;
let nextRefresh = 0;
let pollDelay = pollInterval;
let loading = false;
let inFlightRead = null;

function refreshAccounts(force = false, polling = false) {
  if (!inFlightRead) {
    inFlightRead = readAccounts(force, polling).finally(() => { inFlightRead = null; });
  }
  return inFlightRead;
}

function applySnapshot(snapshot, serverDate) {
  const sampled = Date.parse(snapshot.updated_at);
  if (!Array.isArray(snapshot.accounts) || !Number.isFinite(sampled)) throw Error('账号快照格式异常');
  const now = Date.now();
  const serverTime = Date.parse(serverDate);
  const age = Math.max(0, (Number.isFinite(serverTime) ? serverTime : now) - sampled);
  if (age >= maxSnapshotAge) {
    discardSnapshot('账号快照已超过 24 小时，请重新采集');
    throw Error('账号快照已超过 24 小时，请重新采集');
  }
  expiresAt = now + maxSnapshotAge - age;
  clearTimeout(expiryTimer);
  expiryTimer = setTimeout(expireSnapshot, expiresAt - now);
  schedulingEnabled = snapshot.scheduling_enabled === true;
  const previouslyAuthorized = resetCardsEnabled;
  resetCardsEnabled = snapshot.reset_cards_enabled === true;
  if (previouslyAuthorized && !resetCardsEnabled) cardLookups.clear();
  // A follow-up GET can still serve the snapshot that preceded a timed-out write.
  // Only a newer collection may make an uncertain switch actionable again.
  if (!snapshot.stale) {
    for (const [id, previousSample] of scheduleUncertain) {
      if (sampled > Date.parse(previousSample)) scheduleUncertain.delete(id);
    }
  }
  accounts = snapshot.accounts;
  const operations = snapshot.reset_card_operations || {};
  for (const account of accounts) {
    const previous = cardLookups.get(account.id);
    const op = operations[account.id];
    if (!resetCardsEnabled || !op || previous?.pending) continue;
    const state = previous || {};
    if (state.operation?.id !== op.id || state.operation?.outcome !== op.outcome) {
      recordOperation(state, op);
      state.message = '';
    }
    cardLookups.set(account.id, state);
  }
  const cardAccounts = new Set(accounts.filter(account => account.reset_cards_supported).map(account => account.id));
  for (const id of cardLookups.keys()) {
    if (!cardAccounts.has(id)) cardLookups.delete(id);
  }
  for (const account of accounts) {
    if (scheduleUncertain.has(account.id)) markScheduleUnknown(account);
  }
  updated = snapshot.updated_at;
  warning = [snapshot.warning || (snapshot.stale ? '采集失败，正在显示上次快照' : ''),
    snapshot.reset_card_store_error].filter(Boolean).join(' · ');
  cacheSampled = snapshot.cache_sampled_at || '';
  overloadPending = snapshot.overload_503_pending === true;
  overloadEnabled = snapshot.overload_503_enabled === true;
  overloadSampled = snapshot.overload_503_sampled_at || '';
  nextRefresh = now + (age < monitorRefreshInterval ? monitorRefreshInterval - age : retryInterval);
  pollDelay = pollInterval;
  render();
}

function discardSnapshot(message) {
  clearTimeout(expiryTimer);
  accounts = [];
  updated = '';
  expiresAt = 0;
  cacheSampled = '';
  overloadSampled = '';
  overloadPending = false;
  overloadEnabled = false;
  schedulingEnabled = false;
  resetCardsEnabled = false;
  scheduleUncertain.clear();
  cardLookups.clear();
  el('schedule-notice').hidden = true;
  el('schedule-notice').textContent = '';
  el('search').value = '';
  el('group-filter').replaceChildren(new Option('全部分组', ''));
  el('problem-count').textContent = '数据不可用';
  el('problem-accounts').replaceChildren();
  el('problem-accounts').hidden = true;
  for (const id of ['total', 'healthy', 'stopped', 'abnormal', 'limited', 'expiring']) el(id).textContent = '—';
  el('rows').innerHTML = '<tr><td class="empty" colspan="8">暂时无法读取账号</td></tr>';
  el('meta').textContent = message;
  el('meta').dataset.warning = 'true';
}

function expireSnapshot() {
  if (updated && Date.now() >= expiresAt) discardSnapshot('账号快照已超过 24 小时，请重新采集');
}

function scheduleRefresh() {
  expireSnapshot();
  clearTimeout(timer);
  if (loading || document.hidden) return;
  const remaining = Math.max(0, nextRefresh - Date.now());
  const wait = overloadPending ? Math.min(remaining, pollDelay) : remaining;
  timer = setTimeout(() => refreshAccounts(false, overloadPending && wait < remaining), wait);
}

async function readAccounts(force, polling) {
  loading = true;
  clearTimeout(timer);
  const refresh = el('refresh');
  refresh.disabled = true;
  try {
    const url = force ? '/api/accounts/refresh' : '/api/accounts';
    const options = {cache:'no-store', signal:AbortSignal.timeout(90000)};
    if (force) {
      options.method = 'POST';
      options.headers = {'X-Ops-Token':writeToken};
    }
    const response = await fetch(url, options);
    if (response.status === 401 || response.status === 403 || response.redirected) {
      discardSnapshot('访问已失效，请重新登录后刷新');
      throw Error('访问已失效，请重新登录后刷新');
    }
    if (response.status === 503 || response.status === 404) discardSnapshot('账号数据暂不可用');
    if (!(response.headers.get('Content-Type') || '').includes('application/json')) throw Error('无法读取账号，请检查登录状态');
    const snapshot = await response.json();
    if (!response.ok) throw Error(snapshot.error || '账号同步失败');
    applySnapshot(snapshot, response.headers.get('Date'));
  } catch (error) {
    const message = error.name === 'TimeoutError' ? '同步超时' : error.message || '同步失败';
    expireSnapshot();
    if (updated) {
      warning = (polling ? '过载统计更新失败' : message)+'，正在显示上次快照';
      render();
    } else {
      discardSnapshot(message);
    }
    nextRefresh = Date.now() + retryInterval;
    pollDelay = retryInterval;
  } finally {
    loading = false;
    refresh.disabled = false;
    scheduleRefresh();
  }
}

el('refresh').onclick = () => refreshAccounts(true);
el('search').oninput = render;
el('group-filter').onchange = render;
document.addEventListener('visibilitychange', scheduleRefresh);
window.addEventListener('pagehide', event => {
  if (event.persisted) discardSnapshot('正在验证访问权限…');
});
window.addEventListener('pageshow', event => {
  if (event.persisted) location.reload();
});
refreshAccounts();
