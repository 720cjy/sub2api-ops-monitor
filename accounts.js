'use strict';

let accounts=[], updated="", warning="", cacheSampled="";
let scheduleReadonlyReason = "";
let cardReadonlyReason = "";
let schedulingEnabled = false, canReviewCards = false;
let sitePriorityEnabled = false, sitePriorityView = null;
let timedRestEnabled = false, timedRestView = null;
let siteConfigEnabled = false, sitePriorityReason = '', siteConfigReason = '', timedRestReason = '';
let requestedAccount = Number(new URL(location.href).searchParams.get('account')) || null;
let tuningReviews = [], tuningReviewConflict = null, tuningReviewPending = false;
const requestedGroups = new URL(location.href).searchParams.getAll('tuning_group');
const requestedGroup = requestedGroups[0];
let tuningGroupId = null, multipleGroups = false;
function accountTuningURL(path) {
  return requestedGroups.length ? path+'?tuning_group='+encodeURIComponent(requestedGroup) : path;
}
const schedulePending = new Set();
const scheduleUncertain = scheduleClient.load();
const scheduleRevisions = new Map();
const scheduleServerRevisions = new Map();
let scheduleRevision = 0;
function saveScheduleRequests() {
  scheduleClient.save(scheduleUncertain);
}
const cardLookups = new Map();
const cardCooldowns = new Set();
const visibleCards = new Set();
const queuedCardReads = new Set();
const cardCountTtl = 5 * 60 * 1000;
let runningCardReads = 0, cardCountTimer;
const cardObserver = typeof IntersectionObserver === 'function' ? new IntersectionObserver(entries => {
  for (const entry of entries) {
    const id = Number(entry.target.dataset.cardCount);
    if (entry.isIntersecting) visibleCards.add(id);
    else visibleCards.delete(id);
  }
  updateVisibleCardCounts();
}) : null;
let privateAccessPartial = false;
let scheduleReviewAccounts = null;
let verifiedPrivateAccounts = new Set();
let verifiedScheduleAccounts = new Set();
let overloadSampled = '', overloadPending = false, overloadEnabled = false;
const el = id => document.getElementById(id);
function esc(value){return String(value??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));}
function proxyDaysLeft(a){const n=Date.parse(a.proxy_expires_at||'');return Number.isFinite(n)?(n-Date.now())/86400000:null;}
function proxyExpiring(account) {
  const days = proxyDaysLeft(account);
  return Boolean(account.proxy_name && days !== null && days <= 3);
}
function quotaAlmostUsed(account) { return Number.isFinite(account.used_7d_percent) && account.used_7d_percent >= 90; }
function remaining(a){const n=proxyDaysLeft(a);return n===null?'IP 剩余时间未知':n<0?'IP 已过期':n<1?'IP 不足 1 天':'IP 剩余 '+Math.ceil(n)+' 天';}
function expiry(a){const n=Date.parse(a.expires_at||'');return Number.isFinite(n)?new Date(n).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}):'未提供';}
const sampleFormatter = new Intl.DateTimeFormat('zh-CN', {
  year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit',
  minute:'2-digit', second:'2-digit', hourCycle:'h23'
});
const dailyFormatter = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', year:'numeric', month:'2-digit', day:'2-digit',
  hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'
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

function pendingCardOperation(operation) {
  return ['pending', 'unknown'].includes(operation?.outcome);
}

function cardBlocked(state) {
  return Boolean(state?.waitingFor || state?.receiptUnverified || pendingCardOperation(state?.operation));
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

function cardOutput(state) {
  let receipt = cardReceipt(state?.operation);
  if (receipt && state.waitingFor && state.waitingFor !== state.operation.id)
    receipt = '同账号的另一笔用卡记录（'+receipt+'）';
  return [receipt, state?.quotaPending ? '扣卡已确认，额度待更新' : '', state?.message].filter(Boolean).join(' · ');
}

function cardUseHint(id, state) {
  if (state?.pending) return '正在核对重置卡，请稍候';
  if (cardBlocked(state)) return '上次用卡待核对，请先查询回执';
  if (cardCooldowns.has(id)) return '用卡记录刚更新，请勿连点';
  if (state?.countLoading) return '正在查询卡数';
  if (state?.countSource === 'cached') return '缓存卡数仅供查看，用卡需要实时余额';
  if (currentCardCount(state) === 0) return '没有可用的重置卡';
  return spendableCount(state) ? '核验通过后立即使用 1 张重置卡。影子账号请改选母账号' : '请先查询实时可用卡数';
}

function cardUseDisabled(id, state) {
  return Boolean(state?.pending || cardCooldowns.has(id) || state?.countLoading || cardBlocked(state) || !spendableCount(state));
}

function resetCardControl(account) {
  if (!account.reset_cards_supported || !Number.isSafeInteger(account.id) || account.id <= 0) return '';
  const state = cardLookups.get(account.id);
  const useUnavailable = account.reset_card_shadow ? '影子账号共享母账号额度，请选择母账号用卡' :
    cardReadonlyReason || (!canReviewCards ? '当前用卡操作不可用或未获授权' : '');
  const count = cardCountDisplay(state);
  return '<div class="reset-cards" data-card-count="'+account.id+'"><span class="reset-card-count" role="status" title="'+esc(count.title)+'">'+
    esc(count.label)+'</span><button type="button" data-card-action="use" data-account="'+account.id+
    '" aria-label="为'+esc(account.name)+'使用重置卡，核验通过后立即扣 1 张"'+
    (useUnavailable ? ' disabled' : '')+' title="'+esc(useUnavailable || cardUseHint(account.id, state))+'"'+
    ' aria-disabled="'+Boolean(useUnavailable || cardUseDisabled(account.id, state))+'">使用重置卡</button>'+
    '<button type="button" data-card-action="query" data-account="'+account.id+'" aria-label="'+esc(account.name)+
    ' 的重置卡查询" aria-disabled="'+Boolean(state?.pending)+'">重置卡查询</button>'+
    '<button type="button" data-card-action="acknowledge" data-account="'+account.id+'"'+
    (canReviewCards && state?.operation?.outcome === 'unknown' ? '' : ' hidden')+
    ' aria-disabled="'+Boolean(state?.pending)+'">已核对主站用卡记录</button>'+
    '<output>'+esc(cardOutput(state))+'</output></div>';
}

function showCardState(id, state) {
  if (cardLookups.get(id) !== state) return;
  const button = el('rows').querySelector('[data-card-action="use"][data-account="'+id+'"]');
  if (!button) return;
  button.setAttribute('aria-disabled', String(button.disabled || cardUseDisabled(id, state)));
  if (!button.disabled) button.title = cardUseHint(id, state);
  const group = button.closest('.reset-cards');
  group.querySelector('[data-card-action="query"]').setAttribute('aria-disabled', String(state.pending));
  const acknowledge = group.querySelector('[data-card-action="acknowledge"]');
  acknowledge.hidden = !canReviewCards || state.operation?.outcome !== 'unknown';
  acknowledge.setAttribute('aria-disabled', String(state.pending));
  const count = cardCountDisplay(state);
  const label = group.querySelector('.reset-card-count');
  label.textContent = count.label;
  label.title = count.title;
  group.querySelector('output').textContent = cardOutput(state);
}

function currentCardCount(state) {
  return state?.countAt >= Date.now() - cardCountTtl ? state.count : null;
}

function spendableCount(state) {
  return state?.countSource === 'live' && currentCardCount(state) > 0;
}

function cardCountDisplay(state) {
  if (state?.querying || state?.countLoading) return {label:'重置卡：查询中', title:''};
  const count = currentCardCount(state);
  if (count !== null) {
    const cached = state.countSource === 'cached';
    return {label:cached ? '缓存 '+count+' 张 · 只读' : '重置卡：'+count+' 张',
      title:state.countSummary+(cached ? '（缓存，仅供查看）' : '')};
  }
  if (state?.countHint) return state.countHint;
  return {label:state?.countError ? '重置卡：暂不可查' : '重置卡：待查询', title:''};
}

function setCardCount(state, result) {
  state.count = cardCount(result);
  state.countSummary = cardSummary(result, state.count);
  state.countAt = Date.now();
  state.countSource = result.source;
  state.countError = state.count === null;
  state.countHint = state.count === null ? {
    label:result.source === 'cached' ? '重置卡：暂无缓存' : '重置卡：未知', title:state.countSummary
  } : null;
}

function cardCountFailed(state, status) {
  state.count = null;
  state.countAt = Date.now();
  state.countError = true;
  state.countHint = status === 403 ? {label:'重置卡：未获授权', title:'卡数查询未获授权'} :
    status === 429 ? {label:'重置卡：查询限流', title:'查询限流，稍后重试'} : null;
}

function updateVisibleCardCounts() {
  clearTimeout(cardCountTimer);
  if (document.hidden) return;
  const at = Date.now();
  for (const id of new Set([...visibleCards, ...queuedCardReads])) {
    if (runningCardReads >= 2) break;
    const state = cardLookups.get(id) || {};
    if (state.pending || state.countLoading) continue;
    if (!queuedCardReads.delete(id) && state.countAt >= at - cardCountTtl) continue;
    cardLookups.set(id, state);
    state.countLoading = true;
    runningCardReads++;
    showCardState(id, state);
    readVisibleCardCount(id, state);
  }
  if (visibleCards.size || queuedCardReads.size) cardCountTimer = setTimeout(updateVisibleCardCounts, 60000);
}

async function readVisibleCardCount(id, state) {
  const revision = state.countRevision;
  try {
    const {response, result} = await cardRequest(id, '', {}, true);
    if (cardLookups.get(id) !== state || state.countRevision !== revision) return;
    if (!response.ok) return cardCountFailed(state, response.status);
    setCardCount(state, result);
    await refreshUsedQuota(id, state);
  } catch {
    if (cardLookups.get(id) === state && state.countRevision === revision) cardCountFailed(state);
  } finally {
    if (state.countRevision === revision) state.countLoading = false;
    runningCardReads--;
    showCardState(id, state);
    updateVisibleCardCounts();
  }
}

function cardCount(result) {
  const count = result.available_count;
  if (count !== null && (!Number.isSafeInteger(count) || count < 0)) throw Error('上游返回的卡数无效');
  return count;
}

function cardSummary(result, count) {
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

function loginExpired(response) {
  return response.status === 401 || response.type === 'opaqueredirect' || response.redirected ||
    (response.status >= 300 && response.status < 400);
}

async function cardRequest(id, suffix, options = {}, background = false) {
  const response = await fetch('/api/accounts/'+id+'/reset-cards'+suffix, {
    cache:'no-store', redirect:'manual', signal:AbortSignal.timeout(options.method === 'POST' ? 90000 : 60000),
    ...options
  });
  if (loginExpired(response)) {
    discardSnapshot('访问已失效。请重新登录后核对操作记录', true);
    throw Error('访问已失效');
  }
  if (response.status === 403 && !background) await refreshAccounts();
  const result = await response.json();
  return {response, result};
}

function validCardOperation(operation) {
  return operation && /^[0-9a-f]{32}$/.test(operation.id) && Boolean(cardReceipt(operation));
}

function recordOperation(state, operation) {
  if (!validCardOperation(operation)) return;
  if (state.waitingFor === operation.id && !pendingCardOperation(operation)) state.waitingFor = null;
  // A slower list request can return after a POST. Ledger order is independent of the clock.
  const previous = state.operation;
  if (state.waitingFor && previous?.id === state.waitingFor && operation.id !== state.waitingFor) return;
  if (previous && previous.seq > operation.seq) return;
  if (previous?.id === operation.id) {
    if (previous.outcome !== 'pending' && operation.outcome === 'pending') return;
    if (!pendingCardOperation(previous) && pendingCardOperation(operation)) return;
  }
  if (operation.outcome === 'confirmed' && (previous?.id !== operation.id || previous?.outcome !== 'confirmed')) {
    state.quotaPending = true;
    state.quotaSince = operation.submitted_at || operation.updated_at;
  }
  state.operation = operation;
}

function mergeQuota(account, sample) {
  const sampled = Date.parse(sample?.quota_7d_sampled_at);
  const current = Date.parse(account.quota_7d_sampled_at);
  if (!Number.isFinite(sampled) || !Number.isFinite(sample?.used_7d_percent) || sampled < current) return;
  for (const key of ['used_7d_percent','quota_7d_sampled_at','quota_7d_resets_at']) account[key] = sample[key];
}

async function refreshUsedQuota(id, state) {
  if (!state.operation || !state.quotaPending || cardLookups.get(id) !== state) return;
  const op = state.operation;
  try {
    const {response, result} = await cardRequest(id, '?sample=1', {}, true);
    const row = accounts.find(account => account.id === id);
    if (!row || !response.ok || cardLookups.get(id) !== state || state.operation?.id !== op.id) return;
    const sampled = Date.parse(result.quota_7d_sampled_at);
    const after = Date.parse(state.quotaSince || op.updated_at);
    if (!Number.isFinite(result.used_7d_percent) || !Number.isFinite(sampled) || !Number.isFinite(after)
        || sampled < after) return;
    mergeQuota(row, result);
    state.quota = result;
    state.quotaPending = false;
    render();
  } catch { /* The confirmed receipt stays visible while waiting for a newer quota sample. */ }
}

async function refreshReceipt(id, state) {
  const operator = currentOperator;
  const revision = state.receiptRevision;
  const current = () => canReviewCards && operator === currentOperator && cardLookups.get(id) === state &&
    revision === state.receiptRevision;
  const operationId = state.waitingFor || (pendingCardOperation(state.operation) ? state.operation.id : null);
  let notReceived = false;
  state.receiptUnverified = true;
  if (operationId) {
    const {response, result} = await cardRequest(id, '/operations/'+operationId);
    if (!current()) throw Error('用卡记录读取期间账号权限或操作员已变化');
    if (response.status === 409 && result.receipt_status === 'awaiting_submission') return result.error;
    notReceived = response.status === 404 && result.receipt_status === 'not_received' && state.waitingFor === operationId;
    if (!notReceived) {
      if (!response.ok || !validCardOperation(result.operation) || result.operation.id !== operationId)
        throw Error('暂时无法核对用卡回执');
      recordOperation(state, result.operation);
      if (pendingCardOperation(result.operation)) {
        state.receiptUnverified = false;
        return;
      }
    }
  }
  // A settled or unreceived submission does not account for another operator's newer spend.
  const {response, result} = await cardRequest(id, '/operations/latest');
  if (!current()) throw Error('用卡记录读取期间账号权限或操作员已变化');
  if (!response.ok || (result.operation !== null && !validCardOperation(result.operation)))
    throw Error('暂时无法核对最新用卡记录');
  if (notReceived) state.waitingFor = null;
  recordOperation(state, result.operation);
  state.receiptUnverified = false;
  if (notReceived) {
    return '服务端确认未收到本次用卡提交。请核对最新记录和卡数后再操作。';
  }
}

async function queryCard(id, state) {
  const notes = [];
  const lookupAfterCount = canReviewCards && privateAccessPartial && !verifiedPrivateAccounts.has(id);
  async function lookup() {
    try {
      const note = await refreshReceipt(id, state);
      if (note) notes.push(note);
    } catch {
      notes.push('暂时无法核对用卡回执，请稍后再次查询');
    }
  }
  if (canReviewCards && !lookupAfterCount) {
    await lookup();
    if (cardLookups.get(id) !== state) return;
    state.message = notes.join(' · ');
    showCardState(id, state);
  }
  // Card counts have a separate upstream permission. A failed count read
  // cannot change the recorded outcome or clear the unresolved-operation hold.
  try {
    const {response, result} = await cardRequest(id, '');
    if (response.ok) {
      setCardCount(state, result);
    } else {
      cardCountFailed(state, response.status);
      notes.push('卡数查询失败（'+(result.error || '上游暂不可用')+'）');
    }
  } catch {
    cardCountFailed(state);
    notes.push('卡数暂时无法读取，请稍后再试');
  }
  if (lookupAfterCount && canReviewCards && cardLookups.get(id) === state) {
    // A denied quota read can refresh the list. Verify the receipt afterwards
    // so its own fresh detail authorization decides whether it can be shown.
    await lookup();
  }
  await refreshUsedQuota(id, state);
  if (cardLookups.get(id) === state) state.message = notes.join(' · ');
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

function coolDownCardUse(id) {
  cardCooldowns.add(id);
  setTimeout(() => {
    cardCooldowns.delete(id);
    const state = cardLookups.get(id);
    if (state) showCardState(id, state);
    else render();
  }, 1000);
}

el('rows').addEventListener('keydown', event => {
  if (event.repeat && event.key === 'Enter' && event.target.closest('button[data-card-action="use"]')) {
    event.preventDefault();
  }
});

el('rows').addEventListener('click', async event => {
  const button = event.target.closest('button[data-card-action]');
  if (!button || button.disabled || button.getAttribute('aria-disabled') === 'true') return;
  const id = Number(button.dataset.account);
  const action = button.dataset.cardAction;
  const account = accounts.find(row => row.id === id);
  const operator = currentOperator;
  const state = cardLookups.get(id) || {};
  if (!account?.reset_cards_supported || state.pending || (action !== 'query' && !canReviewCards)) return;
  if (action === 'use' && (cardReadonlyReason || account.reset_card_shadow || cardCooldowns.has(id) || state.countLoading || cardBlocked(state))) return;
  if (action === 'use' && !spendableCount(state)) {
    showCardState(id, state);
    updateVisibleCardCounts();
    return;
  }
  state.countRevision = (state.countRevision || 0) + 1;
  // A superseded background read must not keep the manual result in the loading state.
  state.countLoading = false;
  state.pending = true;
  state.querying = action === 'query';
  if (!state.querying) state.message = '正在核对…';
  cardLookups.set(id, state);
  showCardState(id, state);
  try {
    if (action === 'query') {
      await queryCard(id, state);
      return;
    }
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
    if (action !== 'use') return;
    const {response, result} = await cardRequest(id, '?prepare=1', {headers:{
      'X-Ops-Token':writeToken, 'X-Ops-Seen-Card-Operation':state.operation?.id || 'none'
    }});
    if (cardLookups.get(id) !== state) return;
    recordOperation(state, result.operation);
    if (!response.ok) {
      if (response.status === 409 && validCardOperation(result.operation)) coolDownCardUse(id);
      throw Error(result.error || '查询失败');
    }
    setCardCount(state, result);
    state.message = state.countSummary;
    const active = accounts.find(row => row.id === id);
    if (!canReviewCards || cardReadonlyReason || cardBlocked(state) || !spendableCount(state)) return;
    if (operator !== currentOperator || !active?.reset_cards_supported || active.reset_card_shadow || active.name !== account.name) {
      state.message = '操作员或账号信息已变化，请刷新后核对';
      return;
    }
    if (!result.use_token || !/^[0-9a-f]{32}$/.test(result.operation_id)) {
      state.message = result.available_count === 0 && result.source === 'live'
        ? '当前可用 0 张，无法使用重置卡' : '暂时无法使用重置卡，请检查写入权限';
      return;
    }
    // A fast response can re-enable the row between the clicks of a double-click.
    coolDownCardUse(id);
    state.waitingFor = result.operation_id;
    state.message = '正在提交用卡…';
    showCardState(id, state);
    state.count = null;
    const used = await postCard(id, {use_token:result.use_token}, state);
    if (used.operation.outcome === 'confirmed') {
      if (Number.isSafeInteger(used.available_count) && used.available_count >= 0) {
        setCardCount(state, {available_count:used.available_count, source:'live'});
        state.message = '';
      } else {
        await queryCard(id, state);
        return;
      }
      await refreshUsedQuota(id, state);
    }
  } catch (error) {
    state.message = state.waitingFor && action === 'use' ? '暂未取得回执，请点击重置卡查询核对' :
      error instanceof TypeError || error instanceof SyntaxError ? '连接失败，请查询最新记录' :
      error.message === state.operation?.error ? '' : error.message;
  } finally {
    state.pending = false;
    state.querying = false;
    showCardState(id, state);
    // A receipt can settle after its section was folded, without a new list snapshot.
    if (cardLookups.get(id) === state) {
      const key = sectionFor(accounts.find(row => row.id === id));
      if (foldLabels.has(key)) {
        const badge = el('rows').querySelector('[data-fold="'+key+'"] .section-pending');
        if (badge) badge.textContent = pendingLabel(accounts.filter(row => sectionFor(row) === key));
      }
    }
  }
});

const monitorRefreshInterval = 60 * 60 * 1000;
const problemOrder = ['error', 'limited', 'stopped'];
const statusFilter = el('status-filter');
const statuses = new Map(Array.from(statusFilter.options, option => [option.value, option.text]));
const statusLinks = document.querySelectorAll('[data-status-jump]');
const quickFilters = document.querySelectorAll('[data-quick-filter]');
el('dashboard-nav').href = accountTuningURL('/');
el('tuning-home').href = accountTuningURL('/')+'#tuning';
el('account-tuning-group').onchange = () => {
  const url = new URL(location.href);
  url.searchParams.set('tuning_group', el('account-tuning-group').value);
  location.assign(url.href);
};

function renderTuningGroup(snapshot) {
  const groups = Array.isArray(snapshot.tuning_group_options) ? snapshot.tuning_group_options : [];
  const select = el('account-tuning-group');
  tuningGroupId = snapshot.tuning_group_id ?? null;
  multipleGroups = groups.length > 1 || Boolean(requestedGroup);
  el('account-tuning-choice').hidden = groups.length < 2;
  select.innerHTML = groups.map(group => '<option value="'+esc(group.id)+'">'+esc(group.label)+' · #'+
    esc(group.id)+'</option>').join('');
  select.value = String(tuningGroupId ?? '');
}

// Take one time snapshot per render, independent of the hourly directory refresh.
const expiryStates = new Map();
const threeDays = 3 * 86400000;
let accountBoundaryTimer;
let nextBoundary = Infinity;

function updateExpiryStates() {
  const now = Date.now();
  clearTimeout(accountBoundaryTimer);
  expiryStates.clear();
  // Redraw the list and open detail even if the midnight refresh is still pending.
  nextBoundary = dailyExpiresAt > now ? dailyExpiresAt : Infinity;
  for (const row of accounts) {
    const end = Date.parse(row.expires_at || '');
    if (!Number.isFinite(end)) continue;
    if (end <= now) {
      expiryStates.set(row.id, 'expired');
    } else if (end - now <= threeDays) {
      expiryStates.set(row.id, 'expiring');
      nextBoundary = Math.min(nextBoundary, end);
    } else {
      nextBoundary = Math.min(nextBoundary, end - threeDays);
    }
  }
  // The snapshot is discarded after 24 h. Never schedule a distant, overflowing timer.
  if (nextBoundary < expiresAt) {
    accountBoundaryTimer = setTimeout(() => {
      expireSnapshot();
      if (!document.hidden) render();
    }, Math.max(0, nextBoundary - Date.now()));
  }
}

function sectionFor(row) {
  if (!row) return;
  if (expiryStates.get(row.id) === 'expired') return 'expired';
  if (row.status_category === 'normal' || row.status_category === 'stopped') return row.status_category;
  return 'error'; // Keep rate limits and unconfirmed states visible as issues.
}

function priority(account) {
  if (expiryStates.get(account.id) === 'expired') return -1;
  const index = problemOrder.indexOf(account.status_category);
  if (index >= 0) return index;
  return expiryStates.has(account.id) ? 3 : 4;
}

function byPriority(a, b) {
  return priority(a) - priority(b)
    || Number(expiryStates.has(b.id)) - Number(expiryStates.has(a.id))
    || a.name.localeCompare(b.name, 'zh-CN');
}

function matchesStatus(account, status) {
  if (!status) return true;
  if (status === 'problem') return priority(account) < 4;
  if (status === 'stopped') return account.schedulable === false;
  if (status === 'normal') return sectionFor(account) === 'normal';
  if (status === 'expired' || status === 'expiring') return expiryStates.get(account.id) === status;
  if (status === 'quota-high') return quotaAlmostUsed(account);
  if (status === 'proxy-expiring') return proxyExpiring(account);
  return account.status_category === status;
}

function statusPill(category, label) {
  return '<span class="pill '+esc(category)+'">'+esc(label)+'</span>';
}

const tokenFormatter = new Intl.NumberFormat('zh-CN');
function coloredRate(rate, tone) {
  return '<strong class="rate-'+tone+'">'+rate.toFixed(1)+'%</strong>';
}

function cacheRateCell(account) {
  if (Date.now() >= dailyExpiresAt) return '<span class="muted">待更新</span>';
  const rate = account.cache_hit_rate_today;
  const sample = account.cache_sample_today;
  let reason = '统计未取得';
  if (sample?.requests === 0) reason = '无请求';
  else if (sample?.input_tokens === 0) reason = '无输入 token';
  const stats = sample
    ? '北京时间今日 00:00 起 · '+tokenFormatter.format(sample.requests)+' 次请求 · 输入 '+tokenFormatter.format(sample.input_tokens)+
      ' token · 缓存读取 '+tokenFormatter.format(sample.cache_read_tokens)+' token'
    : Number.isFinite(rate) ? '样本量待同步' : reason;
  const sampledAt = Date.parse(cacheSampled);
  const timestamp = Number.isFinite(sampledAt) ? ' · 截至 '+dailyFormatter.format(sampledAt) : '';
  const tone = rate >= 80 ? 'good' : rate >= 50 ? 'warn' : 'poor';
  const label = Number.isFinite(rate) ? coloredRate(rate, tone) : '<span class="muted">'+reason+'</span>';
  return '<span title="'+esc(stats+timestamp)+'">'+label+'<span class="rate-sr-only"> '+esc(stats)+'</span></span>';
}

function overloadRateCell(account) {
  if (!overloadEnabled) return '<span class="muted">未启用</span>';
  if (Date.now() >= dailyExpiresAt) return '<span class="muted">待更新</span>';
  const rate = account.overload_503_rate_today;
  const sample = account.overload_503_sample_today;
  if (!sample) return '<span class="muted">'+(overloadPending ? '采集中…' : '统计未取得')+'</span>';
  const end = Date.parse(overloadSampled);
  const timestamp = Number.isFinite(end) ? ' · 截至 '+dailyFormatter.format(end) : '';
  if (sample.requests === 0) return '<span class="muted" title="'+esc('北京时间今日 00:00 起，该账号没有已记录的上游尝试'+timestamp)+'">无尝试</span>';
  if (!Number.isFinite(rate)) return '<span class="muted">统计未取得</span>';
  const counts = '北京时间今日 00:00 起 · 过载 503 '+tokenFormatter.format(sample.overloaded)+' 次 ÷ 上游尝试 '+tokenFormatter.format(sample.requests)+' 次（含重试）'+timestamp;
  const tone = rate < 1 ? 'good' : rate < 5 ? 'warn' : 'poor';
  return '<span title="'+esc(counts)+'">'+coloredRate(rate, tone)+'<span class="rate-sr-only"> '+esc(counts)+'</span></span>';
}

function markScheduleUnknown(account) {
  account.schedulable = null;
  account.status = '状态待确认';
  account.status_category = 'error';
  account.healthy = false;
}

function scheduleAccessDeferred(id) {
  return !verifiedScheduleAccounts.has(id) &&
    (scheduleReviewAccounts ? scheduleReviewAccounts.has(id) : privateAccessPartial);
}

function scheduleControl(account) {
  const uncertain = scheduleUncertain.get(account.id);
  if (!Number.isSafeInteger(account.id)) return '<small>调度状态未知</small>';
  const needsAccess = schedulingEnabled && scheduleAccessDeferred(account.id);
  if (needsAccess || uncertain || typeof account.schedulable !== 'boolean') {
    if (!schedulingEnabled) return '<small>调度待核对</small>';
    const disabled = schedulePending.has(account.id) ? ' disabled aria-busy="true"' : '';
    const button = (action, label) => '<button type="button" class="schedule-control" data-schedule="'+account.id+
      '" data-check="'+action+'"'+disabled+'>'+label+'</button>';
    return button('read', '核对调度') + (uncertain?.canAcknowledge ? button('ack', '确认核对并解锁') : '');
  }
  const pending = schedulePending.has(account.id);
  return '<button type="button" role="switch" class="schedule-control" data-schedule="'+account.id+
    '" aria-checked="'+account.schedulable+'" aria-label="'+esc(account.name)+' 的账号调度"'+
    (schedulingEnabled && !pending ? ' title="立即'+(account.schedulable?'暂停':'开启')+'该账号所有分组的调度"' : '')+
    (pending ? ' disabled aria-busy="true"' : !schedulingEnabled ? ' disabled title="'+esc(scheduleReadonlyReason || '当前操作员的调度权限为只读')+'"' : '')+
    '>'+(pending ? '更新中…' : '')+'</button>';
}

function scheduleNotice(id, text, error = false) {
  const note = el('schedule-notice');
  note.hidden = false;
  note.dataset.error = String(error);
  note.dataset.account = String(id);
  note.textContent = text;
}

el('rows').addEventListener('click', async event => {
  const button = event.target.closest('button[data-schedule]');
  if (!button || button.disabled || !schedulingEnabled) return;
  const id = Number(button.dataset.schedule);
  const account = accounts.find(row => row.id === id);
  if (!account || schedulePending.has(id)) return;
  const check = button.dataset.check;
  const current = scheduleUncertain.get(id);
  const startingRevision = scheduleServerRevisions.get(id) || 0;
  const previous = account.schedulable;
  const initialState = {schedulable:previous, status:account.status, status_category:account.status_category, healthy:account.healthy};
  let request = current?.request;
  let body;
  if (check === 'ack') {
    if (!current?.canAcknowledge || !confirm('请先在主站确认此前的调度操作已结束，且该账号当前仍为'+
      (current.observed ? '开启' : '暂停')+'。确认已核对并解锁？')) return;
    body = {acknowledge_operation_id:current.serverId};
  } else if (!check) {
    if (current || scheduleAccessDeferred(id) || typeof previous !== 'boolean') return;
    body = scheduleClient.change(id, previous);
    if (!body) return;
    request = body.operation_id;
    scheduleUncertain.set(id, {request});
    saveScheduleRequests();
  }
  schedulePending.add(id);
  button.disabled = true;
  try {
    const response = await scheduleClient.send(id, body, request);
    if (loginExpired(response)) {
      discardSnapshot('访问已失效，请重新登录后核对调度状态', true);
      return;
    }
    const result = await response.json();
    const row = accounts.find(item => item.id === id);
    if (!row || !schedulingEnabled) return;
    const seen = scheduleServerRevisions.get(id) || 0;
    const revision = result.schedule_revision;
    // A later operator can have opened another hold before this HTTP reply arrives.
    if (Number.isSafeInteger(revision)) {
      if (revision < seen) return;
      scheduleServerRevisions.set(id, revision);
    } else if (seen > startingRevision) return;
    // Scheduling is site-wide. Its receipt cannot tell which group still has a manual hold.
    const holdNote = multipleGroups ? '' : scheduleClient.tuningNote(result);
    if (!multipleGroups && row.tuning && typeof result.tuning_hold === 'boolean') row.tuning.hold = result.tuning_hold;
    if (result.outcome === 'pending' && result.id === id && /^[0-9a-f]{32}$/.test(result.operation_id)) {
      scheduleUncertain.set(id, {request:request || result.operation_id, serverId:result.operation_id,
        observed:result.observed_schedulable, canAcknowledge:check === 'read' && typeof result.observed_schedulable === 'boolean'});
      markScheduleUnknown(row);
      const observed = typeof result.observed_schedulable === 'boolean'
        ? '主站当前显示调度'+(result.observed_schedulable?'开启':'暂停')+'，早先的请求仍可能生效。' : '';
      scheduleNotice(id, observed+'调度结果待核对。'+holdNote, true);
    } else if (scheduleClient.verified(id, response, result)) {
      for (const key of ['schedulable', 'status', 'status_category', 'healthy']) row[key] = result[key];
      verifiedScheduleAccounts.add(id);
      scheduleUncertain.delete(id);
      if (row.reset_cards_supported) {
        queuedCardReads.add(id);
        updateVisibleCardCounts();
      }
      scheduleNotice(id, (result.error || ('已确认账号「'+row.name+'」的调度'+(row.schedulable?'开启':'暂停')+'。'))+holdNote, !response.ok);
      if (multipleGroups) await refreshAfterChange();
    } else if (!check && result.outcome === 'not_sent') {
      scheduleUncertain.delete(id);
      if (row.schedulable === null) Object.assign(row, initialState);
      scheduleNotice(id, (result.error || '本次请求未更改调度。')+holdNote, true);
    } else {
      throw Error(result.error || '未能确认调度结果');
    }
  } catch (error) {
    const row = accounts.find(item => item.id === id);
    if (row && schedulingEnabled && (scheduleServerRevisions.get(id) || 0) <= startingRevision) {
      scheduleUncertain.set(id, {request, serverId:current?.serverId});
      markScheduleUnknown(row);
      scheduleNotice(id, (error.message || '连接中断')+'。请点击“核对调度”读取该账号的最新状态。', true);
    }
  } finally {
    scheduleRevisions.set(id, ++scheduleRevision);
    saveScheduleRequests();
    schedulePending.delete(id);
    if (updated) {
      render();
      let target = el('rows').querySelector('[data-schedule="'+id+'"]');
      if (target?.closest('tr')?.hidden) {
        const key = sectionFor(accounts.find(row => row.id === id));
        if (foldLabels.has(key)) target = el('rows').querySelector('[data-fold="'+key+'"]');
      }
      target?.focus({preventScroll:true});
    }
  }
});

function accountParameters(account) {
  const tuning = account.tuning;
  const current = tuning?.current || account;
  if (current.concurrency == null && current.priority == null) return '';
  const stamp = tuning?.current ? tuning.verified_at * 1000 : Date.parse(updated);
  const verified = Number.isFinite(stamp) && stamp > 0
    ? '<small><time>'+esc(sampleFormatter.format(stamp))+'</time></small>' : '';
  return '<small>并发 '+esc(current.concurrency ?? '—')+' · 优先级 '+esc(current.priority ?? '—')+'</small>'+verified;
}

function tuningSummary(account) {
  const tuning = account.tuning;
  if (!tuning) return '';
  const sample = tuning.sample;
  const metrics = sample && sample.success + sample.failed;
  const stats = metrics ? (metrics / 180).toFixed(1)+' RPM · '+metrics+' 次 · 失败 '+
    (100 * sample.failed / metrics).toFixed(1)+'% · 503 过载 '+(100 * sample.overloaded / metrics).toFixed(1)+'%' : '';
  const decision = {stable:'稳定升档', reduce:'过载降并发', backup:'高过载降至备用', severe:'高过载降并发'}[tuning.decision || ''];
  const previous = tuning.previous, target = tuning.target;
  const change = previous && target ? (decision || '最近调参')+' '+previous.concurrency+'/'+previous.priority+
    ' → '+target.concurrency+'/'+target.priority : '';
  const policy = tuning.rest_until ? '静置至 '+sampleFormatter.format(tuning.rest_until*1000) :
    tuning.waiting_503 ? '503 移组待复核' : '';
  const signal = tuning.score;
  const checks = [];
  if (signal && tuning.selected && !policy) {
    checks.push('采样截至 '+sampleFormatter.format(signal.at*1000));
    if (Date.now()/1000-signal.at > 240) {
      checks.push('样本已过期');
    } else {
      checks.push(signal.full ? '首字最慢一类超 5 秒 '+signal.worst+'/10，落后同类 '+signal.behind+' 类' : '首字同类样本不足');
      if (signal.behind === 1) checks.push('单类异常，仅观察');
      checks.push((signal.warning ? 'TPS 预警' : '长回复')+' · 低于 15 tok/s '+signal.low_tps+'/'+signal.tps_count);
      if (tuning.tps_enabled && Number.isInteger(signal.tps_new)) {
        checks.push('本次 TPS 新样本 '+signal.tps_new+'/10');
      }
    }
  }
  const reason = [tuning.selected === false ? '候选 · 未参与' : '', tuning.reason, tuning.notice, policy].filter(Boolean).join(' · ');
  const at = tuning.changed_at ? sampleFormatter.format(tuning.changed_at * 1000) : '';
  const lines = [reason, [change, at].filter(Boolean).join(' · '), stats, ...checks].filter(Boolean);
  if (!lines.length) lines.push('等待自动调参');
  return '<div class="detail-tuning"><strong>自动调参</strong>'+
    lines.map(line=>'<div>'+esc(line)+'</div>').join('')+'</div>';
}

function tuningResume(account) {
  const tuning = account.tuning;
  if (schedulingEnabled && tuning?.can_resume && !tuning.hold && tuning.selected && !tuning.pending && !tuning.rest_until) {
    return '<button type="button" class="tuning-resume" data-tuning-hold="'+account.id+
      '" title="账号继续接单，只停止自动调参">暂挂自动调参</button>';
  }
  return schedulingEnabled && tuning?.can_resume && tuning.hold && !tuning.pending && account.schedulable === true
    ? '<button type="button" class="tuning-resume" data-tuning-resume="'+account.id+'">恢复自动调参</button>' : '';
}

el('rows').addEventListener('click', async event => {
  const button = event.target.closest('button[data-tuning-resume]');
  if (!button || button.disabled || !schedulingEnabled) return;
  const id = Number(button.dataset.tuningResume);
  const row = accounts.find(account => account.id === id);
  if (!Number.isSafeInteger(id) || id <= 0 || !row?.tuning?.hold || row.tuning.pending ||
      row.schedulable !== true || schedulePending.has(id) || scheduleUncertain.has(id)) return;
  button.disabled = true;
  try {
    const response = await fetch(accountTuningURL('/api/accounts/'+id+'/tuning/resume'), {
      method:'POST', cache:'no-store', redirect:'manual', signal:AbortSignal.timeout(30000),
      headers:{'Content-Type':'application/json', 'X-Ops-Token':writeToken}, body:JSON.stringify({hold_ref:row.tuning.hold_ref})
    });
    if (loginExpired(response)) {
      discardSnapshot('访问已失效，请重新登录', true);
      return;
    }
    const result = await response.json();
    if (!response.ok) throw Error(result.error || '未能恢复自动调参');
    await refreshAfterChange();
    if (schedulingEnabled) scheduleNotice(id, '已解除自动调参暂挂');
  } catch (error) {
    scheduleNotice(id, error.message || '暂时无法核对状态', true);
  } finally {
    button.disabled = false;
  }
});


el('rows').addEventListener('click', async event => {
  const button = event.target.closest('button[data-tuning-hold]');
  if (!button || button.disabled) return;
  const id = Number(button.dataset.tuningHold);
  if (!Number.isSafeInteger(id) || id <= 0 || schedulePending.has(id)) return;
  button.disabled = true;
  try {
    const response = await fetch(accountTuningURL('/api/accounts/'+id+'/tuning/hold'), {
      method:'POST', cache:'no-store', redirect:'manual', signal:AbortSignal.timeout(30000),
      headers:{'Content-Type':'application/json', 'X-Ops-Token':writeToken}, body:'{}'});
    if (loginExpired(response)) return discardSnapshot('访问已失效，请重新登录', true);
    const result = await response.json();
    if (!response.ok) throw Error(result.error || '未能暂挂自动调参');
    await refreshAfterChange();
    if (schedulingEnabled) scheduleNotice(id, '账号继续接单，已暂挂自动调参');
  } catch (error) {
    scheduleNotice(id, error.message || '暂时无法核对状态', true);
  } finally {
    button.disabled = false;
  }
});

function selectedTuningReview() {
  const ref = el('tuning-review-account').value;
  return tuningReviews.find(ticket => ticket.operation_id === ref);
}

function renderTuningReview() {
  const select = el('tuning-review-account'), button = el('tuning-review');
  const conflictButton = el('tuning-review-conflict'), ticket = selectedTuningReview();
  select.hidden = tuningReviews.length < 2;
  select.disabled = button.disabled = conflictButton.disabled = tuningReviewPending;
  button.hidden = !ticket;
  button.textContent = ticket ? '核对并结案 · 账号 '+ticket.account_id : '';
  conflictButton.hidden = !ticket || tuningReviewConflict?.ref !== ticket.operation_id;
}

function showTuningControls(health, ticket, tickets) {
  const status = el('tuning-health'), select = el('tuning-review-account');
  status.textContent = health ? ['自动调参', health.error || health.waiting,
    health.last_evaluated_at ? '最近完成评估 '+sampleFormatter.format(Date.parse(health.last_evaluated_at)) : '尚无已完成评估'].filter(Boolean).join(' · ') : '';
  tuningReviews = schedulingEnabled ? (tickets ?? (ticket ? [ticket] : [])) : [];
  const previous = select.value;
  select.innerHTML = tuningReviews.map(row => '<option value="'+esc(row.operation_id)+'">账号 '+esc(row.account_id)+'</option>').join('');
  select.value = tuningReviews.some(row => row.operation_id === previous) ? previous : tuningReviews[0]?.operation_id || '';
  if (tuningReviewConflict?.ref !== select.value) tuningReviewConflict = null;
  renderTuningReview();
}

el('tuning-review-account').onchange = () => {
  tuningReviewConflict = null;
  renderTuningReview();
};

async function closeTuningReview(acceptConflict = false) {
  const ticket = selectedTuningReview();
  if (!ticket || !schedulingEnabled || tuningReviewPending) return;
  const before = ticket.before, after = ticket.after;
  const action = {remove:'移出原分组', return:'恢复原分组', adjust:'优先级调整'}[ticket.action];
  const conflict = tuningReviewConflict;
  if (acceptConflict && conflict?.ref !== ticket.operation_id) return;
  const message = acceptConflict ? '请在主站确认账号 '+ticket.account_id+' 的回组写入已经结束，当前仅在原分组 '+
    conflict.group+'，实际并发/优先级为 '+conflict.actual.concurrency+'/'+conflict.actual.priority+
    '，原操作目标为 '+after.concurrency+'/'+after.priority+'。确认后记录实际参数并暂挂该账号。' :
    ticket.phase === 'policy' ? '请在主站核对账号 '+ticket.account_id+' 的'+action+
      '和优先级 '+before.priority+' → '+after.priority+'。确认写入已结束？实际符合目标则接手记录，保持原值则暂挂，状态不符会阻止结案。' :
      '已在主站核对账号 '+ticket.account_id+' 的调参记录（并发/优先级 '+before.concurrency+'/'+before.priority+
      ' → '+after.concurrency+'/'+after.priority+'），并确认该写入已经结束？结案后此账号保持暂挂，其他账号继续评估。';
  if (!confirm((multipleGroups ? '分组 #'+tuningGroupId+' · ' : '')+message)) return;
  const payload = {account_id:ticket.account_id, operation_id:ticket.operation_id};
  if (acceptConflict) Object.assign(payload, {accept_parameter_conflict:true, observed_parameters:conflict.actual});
  tuningReviewPending = true;
  tuningReviewConflict = null;
  renderTuningReview();
  const operator = currentOperator;
  try {
    const response = await fetch(accountTuningURL('/api/tuning/close-review'), {method:'POST', redirect:'manual', cache:'no-store',
      signal:AbortSignal.timeout(30000), headers:{'Content-Type':'application/json','X-Ops-Token':writeToken},
      body:JSON.stringify(payload)});
    if (loginExpired(response)) return discardSnapshot('访问已失效，请重新登录', true);
    const result = await response.json();
    const observed = result.parameter_conflict;
    if (response.status === 409 && observed?.actual && observed.return_group === ticket.return_group &&
        schedulingEnabled && currentOperator === operator && selectedTuningReview()?.operation_id === ticket.operation_id) {
      tuningReviewConflict = {ref:ticket.operation_id, group:observed.return_group, actual:observed.actual};
    }
    if (!response.ok) throw Error(result.error || '结案失败，请刷新核对');
    await refreshAfterChange();
  } catch (error) {
    el('tuning-health').textContent = error.message || '暂时无法读取结案回执';
  } finally {
    tuningReviewPending = false;
    renderTuningReview();
  }
}

el('tuning-review').onclick = () => closeTuningReview();
el('tuning-review-conflict').onclick = () => closeTuningReview(true);

const foldLabels = new Map([
  ['normal', '正常账号'], ['expired', '过期账号'], ['error', '异常'], ['stopped', '调度停止']
]);
const openSections = new Set();
const foldsKey = 'monitor-account-sections-v1';
try {
  for (const key of JSON.parse(sessionStorage.getItem(foldsKey) || '[]')) {
    if (foldLabels.has(key)) openSections.add(key);
  }
} catch { /* The in-memory state still works when storage is unavailable. */ }

const groupIcons = {
  normal: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M8 12l3 3 5-6',
  expired: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3.5 2',
  error: 'M10.2 4a2.1 2.1 0 0 1 3.6 0l8 14a2 2 0 0 1-1.8 3H4a2 2 0 0 1-1.8-3zM12 10v4m0 3v.5',
  stopped: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M10 9v6m4-6v6'
};

// The four cards count mutually exclusive sections. The diagnostics below can overlap.
let overviewKey = null;
function renderOverview() {
  const counts = new Map([...foldLabels.keys()].map(key => [key, 0]));
  for (const row of accounts) {
    const key = sectionFor(row);
    counts.set(key, counts.get(key) + 1);
  }
  const signature = [...counts.values()].join(',');
  if (overviewKey === signature) return;
  overviewKey = signature;
  el('account-overview').innerHTML = [...counts].map(([key, count]) => {
    const percent = accounts.length ? Math.round(100 * count / accounts.length) : 0;
    const label = foldLabels.get(key);
    return '<button type="button" class="account-kpi" data-section="'+key+'" aria-controls="account-list" '+
      'title="'+(count?'清除筛选并查看分区':'暂无账号')+'" aria-label="'+label+' '+count+' 个，占比 '+percent+'%'+(count?'，查看分区':'')+'"'+(count?'':' disabled')+'>'+
      '<span><span class="kpi-title"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+groupIcons[key]+'"/></svg>'+
      label+'</span><strong>'+count+'</strong></span>'+
      '<svg class="kpi-ring" viewBox="0 0 64 64" aria-hidden="true">'+
      '<g stroke="currentColor" stroke-width="5" fill="none"><circle cx="32" cy="32" r="27" opacity=".15"/>'+
      '<circle cx="32" cy="32" r="27" pathLength="100" stroke-dasharray="'+percent+' 100" transform="rotate(-90 32 32)"/></g>'+
      '<text text-anchor="middle" x="32" y="37">'+percent+'%</text></svg></button>';
  }).join('');
}

function saveSections() {
  try { sessionStorage.setItem(foldsKey, JSON.stringify([...openSections])); } catch { /* Optional. */ }
}

el('account-overview').addEventListener('click', event => {
  const key = event.target.closest('button[data-section]')?.dataset.section;
  if (!foldLabels.has(key) || !updated) return;
  openSections.add(key);
  saveSections();
  el('search').value = '';
  el('group-filter').value = '';
  statusFilter.value = '';
  statusFilter.onchange();
  const header = el('rows').querySelector('[data-fold="'+key+'"]');
  header?.focus({preventScroll:true});
  header?.scrollIntoView({block:'start', inline:'nearest'});
});

// Details use the current, visible directory row. Never persist a copy or duplicate write controls.
const detail = el('account-detail');
const compactDetail = window.matchMedia?.('(max-width: 1080px)');
let selectedAccount = null;
let currentOperator;

function accountEmail(row) {
  return '<small class="account-email">'+esc(row.email || '邮箱未提供')+'</small>';
}

function accountName(row) {
  const name = '<strong>'+esc(row.name)+'</strong>';
  if (!Number.isSafeInteger(row.id) || row.id <= 0) return name;
  return '<button class="view-account" type="button" data-view-account="'+row.id+
    '" aria-label="查看 '+esc(row.name)+' 的账号详情" aria-controls="account-detail" aria-expanded="'+
    (selectedAccount === row.id)+'">'+name+'</button>';
}

function renderDetail(row) {
  const current = row.tuning?.current || row;
  const schedule = typeof row.schedulable === 'boolean' ? (row.schedulable ? '已开启' : '已停止') : '待核对';
  const field = (name, value) => '<dt>'+name+'</dt><dd>'+esc(value ?? '—')+'</dd>';
  const groupNames = (row.groups || []).join('、') || groupFallback(row);
  el('detail-content').innerHTML =
    '<div class="detail-name"><strong>'+esc(row.name)+'</strong>'+accountEmail(row)+'</div>'+
    '<p><a href="/?account_id='+encodeURIComponent(row.id)+'">查看该账号的请求日志</a></p>'+
    '<dl class="detail-status">'+field('当前状态', accountStatus(row).label)+field('调度', schedule)+
      field('分组', groupNames)+field('代理', proxyLabel(row))+
      (row.proxy_name ? field('代理剩余', remaining(row)) : '')+'</dl>'+
    '<div class="detail-quota"><strong>7 日额度已用</strong>'+quotaCell(row)+'</div>'+
    '<dl><dt>缓存命中 · 今日</dt><dd>'+cacheRateCell(row)+'</dd>'+
      '<dt>503 过载 · 今日</dt><dd>'+overloadRateCell(row)+'</dd>'+
      field('并发', current.concurrency)+field('优先级', current.priority)+
      field('账号到期', expiry(row)+(sectionFor(row)==='expired' ? ' · 已过期' : ''))+'</dl>'+
    tuningSummary(row)+sitePriorityPanel(row.id)+timedRestPanel(row.id);
}

const siteFields = {priority:'优先级', concurrency:'并发', groups:'分组'};
function siteValue(field, value, choices = []) {
  if (field !== 'groups') return String(value);
  const names = new Map(choices.map(group => [group.id, group.name]));
  return (value || []).map(id => (names.get(id) || '分组')+' #'+id).join('、') || '无分组';
}

function blockedPanel(title, reason) {
  return '<section aria-label="'+title+'"><strong>'+title+'</strong><p class="muted">不可操作：'+esc(reason)+'</p></section>';
}

function sitePriorityPanel(id) {
  if (!sitePriorityEnabled) return sitePriorityReason ? blockedPanel('人工调整', sitePriorityReason) : '';
  const view = sitePriorityView?.id === id ? sitePriorityView : {};
  const snapshot = view.snapshot;
  const disabled = view.busy ? ' disabled' : '';
  const button = (action, text) => '<button type="button" data-site-priority="'+action+'"'+disabled+'>'+text+'</button>';
  let controls = '';
  if (snapshot?.operation_id) {
    const field = snapshot.pending_field || 'priority';
    controls = '<p>待核对 '+esc(siteFields[field])+' 目标 '+
      esc(siteValue(field, snapshot.pending_target ?? snapshot.target_priority))+'</p>'+
      button('verify', '核对回执')+' '+button('acknowledge', '确认写入已结束');
  } else if (snapshot) {
    controls = '<p><label>目标优先级 <input id="site-priority-value" type="number" min="0" max="2147483647" step="1" value="'+
      esc(view.target ?? snapshot.priority)+'"'+disabled+'></label> '+button('change', '保存优先级')+'</p>';
    if (siteConfigEnabled && Array.isArray(snapshot.group_choices)) {
      const choices = [...snapshot.group_choices];
      for (const gid of snapshot.groups) {
        if (!choices.some(group => group.id === gid)) choices.push({id:gid, name:'已停用或不可选'});
      }
      const selected = new Set(view.groups ?? snapshot.groups);
      controls += '<p><label>目标并发 <input id="site-concurrency-value" type="number" min="1" max="1000" step="1" value="'+
        esc(view.concurrency ?? snapshot.concurrency)+'"'+disabled+'></label> '+button('concurrency', '保存并发')+'</p>'+
        '<fieldset class="site-groups"><legend>所属分组（全部取消即退出所有分组）</legend>'+choices.map(group =>
          '<label><input type="checkbox" data-site-group="'+group.id+'"'+(selected.has(group.id) ? ' checked' : '')+disabled+'> '+
          esc(group.name)+' #'+group.id+'</label>').join('')+'</fieldset>'+button('groups', '保存分组');
    } else if (siteConfigReason) {
      controls += '<p class="muted">并发和分组不可操作：'+esc(siteConfigReason)+'</p>';
    }
  }
  return '<section aria-label="人工调整"><strong>人工优先级、并发和分组</strong> '+button('inspect', '读取主站')+
    (snapshot ? '<p>当前 '+esc(snapshot.priority)+(snapshot.concurrency ? ' · 并发 '+esc(snapshot.concurrency) : '')+
      ' · 分组 '+esc(siteValue('groups', snapshot.groups, snapshot.group_choices))+'</p>'+controls : '')+
    '<p role="status">'+esc(view.message || '')+'</p></section>';
}

el('detail-content').addEventListener('input', event => {
  if (event.target.id === 'site-priority-value' && sitePriorityView) sitePriorityView.target = event.target.value;
  if (event.target.id === 'site-concurrency-value' && sitePriorityView) sitePriorityView.concurrency = event.target.value;
  const gid = Number(event.target.dataset?.siteGroup);
  if (gid && sitePriorityView?.snapshot) {
    const selected = new Set(sitePriorityView.groups ?? sitePriorityView.snapshot.groups);
    if (event.target.checked) selected.add(gid); else selected.delete(gid);
    sitePriorityView.groups = [...selected].sort((a, b) => a - b);
  }
});

el('detail-content').addEventListener('click', async event => {
  const action = event.target.closest('button[data-site-priority]')?.dataset.sitePriority;
  if (!action || !sitePriorityEnabled || selectedAccount === null || sitePriorityView?.busy) return;
  const id = selectedAccount;
  const view = sitePriorityView?.id === id ? sitePriorityView : {id};
  const snapshot = view.snapshot;
  const payload = {action};
  if (action === 'concurrency') {
    const input = el('site-concurrency-value');
    payload.action = 'change';
    payload.concurrency = input.valueAsNumber;
    if (!snapshot || !input.checkValidity() || !Number.isInteger(payload.concurrency)) return input.reportValidity();
    payload.ref = snapshot.ref;
    if (!confirm('将账号 #'+id+' 的并发从 '+snapshot.concurrency+' 改为 '+payload.concurrency+'？')) return;
  } else if (action === 'groups') {
    if (!snapshot) return;
    const target = view.groups ?? snapshot.groups;
    Object.assign(payload, {action:'change', group_ids:target, ref:snapshot.ref});
    if (!confirm('将账号 #'+id+' 的分组从 '+siteValue('groups', snapshot.groups, snapshot.group_choices)+' 改为 '+
        siteValue('groups', target, snapshot.group_choices)+'？加入分组后可能立即接单。')) return;
  } else if (action === 'change') {
    const input = el('site-priority-value');
    payload.priority = input.valueAsNumber;
    if (!snapshot || !input.checkValidity() || !Number.isInteger(payload.priority)) return input.reportValidity();
    payload.ref = snapshot.ref;
    if (!confirm('将账号 #'+id+' 的优先级从 '+snapshot.priority+' 改为 '+payload.priority+'？')) return;
  } else if (action !== 'inspect') {
    if (!snapshot?.operation_id) return;
    payload.operation_id = snapshot.operation_id;
    if (action === 'acknowledge') {
      if (!confirm('是否已在主站确认写入已经结束？将以主站当前实际值结案，请勿重复提交原操作。')) return;
      payload.ref = snapshot.ref;
    }
  }
  const redraw = () => {
    const row = accounts.find(account => account.id === id);
    if (sitePriorityView === view && selectedAccount === id && row) renderDetail(row);
  };
  sitePriorityView = view;
  view.busy = true;
  view.message = '正在核对主站…';
  redraw();
  try {
    const response = await fetch('/api/accounts/'+id+'/site-priority', {method:'POST', cache:'no-store',
      redirect:'manual', signal:AbortSignal.timeout(45000),
      headers:{'Content-Type':'application/json', 'X-Ops-Token':writeToken}, body:JSON.stringify(payload)});
    if (loginExpired(response)) return discardSnapshot('访问已失效，请重新登录后刷新', true);
    const reply = await response.json();
    view.snapshot = response.ok && action === 'inspect' && reply.ref && Array.isArray(reply.groups) ? reply : null;
    view.target = view.concurrency = view.groups = undefined;
    view.message = reply.error || (action === 'inspect' ? '已读回主站状态' :
      '主站已核对'+(Number.isInteger(reply.priority) ? '，当前优先级 '+reply.priority : '')+
      (Number.isInteger(reply.concurrency) ? '，并发 '+reply.concurrency : '')+
      (Array.isArray(reply.groups) ? '，分组 '+siteValue('groups', reply.groups, snapshot?.group_choices) : '')+'，请重新读取后再操作');
    if (response.ok && action !== 'inspect') await refreshAfterChange();
  } catch {
    view.snapshot = null;
    view.message = '请求结果未确认，请重新读取主站及待核对回执';
  } finally {
    view.busy = false;
    redraw();
  }
});

function timedRestPanel(id) {
  if (!timedRestEnabled) return timedRestReason ? blockedPanel('定时停调', timedRestReason) : '';
  const view = timedRestView?.id === id ? timedRestView : {};
  const snapshot = view.snapshot;
  const disabled = view.busy ? ' disabled' : '';
  const button = (action, text) => '<button type="button" data-timed-rest="'+action+'"'+disabled+'>'+text+'</button>';
  let controls = '';
  if (snapshot?.rest) {
    const rest = snapshot.rest;
    const label = {resting:'等待恢复', pausing:'暂停待核对', resuming:'恢复待核对', review:'账号状态已变化'}[rest.phase];
    controls = '<p>'+esc(label)+(rest.group_id ? ' · 分组 #'+esc(rest.group_id) : '')+
      ' · '+esc(new Date(rest.until * 1000).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai'}))+
      ' 北京时间 · '+esc(rest.reason)+'</p>'+
      (rest.phase === 'resting' ? button('restore', '提前恢复接单')+' ' : '')+button('close', '核对并结案');
  } else if (snapshot?.schedulable) {
    controls = '<label>分钟 <input id="timed-rest-minutes" type="number" min="1" max="1440" required value="'+
      esc(view.minutes ?? 30)+'"'+disabled+'></label> '+
      '<label>原因 <input id="timed-rest-reason" type="text" maxlength="120" required value="'+esc(view.reason ?? '')+
      '"'+disabled+'></label> '+button('start', '开始停调');
  }
  return '<section aria-label="定时停调"><strong>定时停调</strong> '+button('inspect', '读取主站')+
    (snapshot ? '<p>影响该账号所有接单'+
      (snapshot.groups.length ? ' · 分组 '+esc(snapshot.groups.join('、')) : ' · 无分组')+
      '</p>'+controls : '')+'<p role="status">'+esc(view.message || '')+'</p></section>';
}

el('detail-content').addEventListener('input', event => {
  if (!timedRestView) return;
  if (event.target.id === 'timed-rest-minutes') timedRestView.minutes = event.target.value;
  if (event.target.id === 'timed-rest-reason') timedRestView.reason = event.target.value;
});

el('detail-content').addEventListener('click', async event => {
  const action = event.target.closest('button[data-timed-rest]')?.dataset.timedRest;
  if (!action || !timedRestEnabled || selectedAccount === null || timedRestView?.busy) return;
  const id = selectedAccount;
  const view = timedRestView?.id === id ? timedRestView : {id};
  const snapshot = view.snapshot;
  const payload = {action};
  if (action !== 'inspect') {
    if (!snapshot?.ref) return;
    payload.ref = snapshot.ref;
    if (action === 'start') {
      const minutes = el('timed-rest-minutes'), reason = el('timed-rest-reason');
      if (!minutes.reportValidity() || !reason.reportValidity()) return;
      payload.minutes = minutes.valueAsNumber;
      payload.reason = reason.value.trim();
      if (!payload.reason) return;
      if (!confirm('暂停账号 #'+id+' 在全部分组接单 '+payload.minutes+' 分钟？')) return;
    } else if (action === 'restore' && !confirm('现在恢复账号 #'+id+' 接单？')) return;
    else if (action === 'close' && !confirm('确认已在主站核对本次写入结束？结案会取消自动恢复，保留主站当前状态。')) return;
  }
  const redraw = () => {
    const row = accounts.find(account => account.id === id);
    if (timedRestView === view && selectedAccount === id && row) renderDetail(row);
  };
  timedRestView = view;
  view.busy = true;
  view.message = '正在核对主站…';
  redraw();
  try {
    const response = await fetch('/api/accounts/'+id+'/manual-rest', {method:'POST', cache:'no-store',
      redirect:'manual', signal:AbortSignal.timeout(45000),
      headers:{'Content-Type':'application/json', 'X-Ops-Token':writeToken}, body:JSON.stringify(payload)});
    if (loginExpired(response)) return discardSnapshot('访问已失效，请重新登录后刷新', true);
    const reply = await response.json();
    view.snapshot = response.ok && action === 'inspect' && reply.ref && Array.isArray(reply.groups) ? reply : null;
    view.message = reply.error || ({resting:'已暂停接单，等待到期恢复', restored:'已恢复接单',
      closed:'已核对结案'}[reply.outcome] ?? '已读回主站状态');
    if (response.ok && action !== 'inspect') {
      // The account may move to a collapsed section once its scheduling flag changes.
      if (timedRestView === view) scheduleNotice(id, '账号 #'+id+' · '+view.message);
      await refreshAfterChange();
    }
  } catch {
    view.snapshot = null;
    view.message = '结果未确认，请重新读取主站和我的停调记录';
  } finally {
    view.busy = false;
    redraw();
  }
});

function detailTrigger() {
  return el('rows').querySelector('[data-view-account="'+selectedAccount+'"]');
}

function closeDetail(restoreFocus = false) {
  if (selectedAccount === null) return;
  const trigger = detailTrigger();
  selectedAccount = null;
  sitePriorityView = null;
  timedRestView = null;
  trigger?.setAttribute('aria-expanded','false');
  if (detail.open) detail.close();
  el('detail-content').replaceChildren();
  if (restoreFocus) trigger?.focus({preventScroll:true});
}

el('rows').addEventListener('click', event => {
  const trigger = event.target.closest('button[data-view-account]');
  if (!trigger || trigger.closest('tr')?.hidden) return;
  const id = Number(trigger.dataset.viewAccount);
  if (!Number.isSafeInteger(id) || id <= 0) return;
  const row = accounts.find(item => item.id === id);
  if (!row) return;
  if (selectedAccount === id) return closeDetail(true);
  closeDetail();
  selectedAccount = id;
  trigger.setAttribute('aria-expanded','true');
  renderDetail(row);
  if (compactDetail?.matches) detail.showModal();
  else detail.show();
  detail.scrollTop = 0;
});

el('close-detail').onclick = () => closeDetail(true);
detail.addEventListener('cancel', event => {
  event.preventDefault();
  closeDetail(true);
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && detail.open && !event.defaultPrevented) {
    event.preventDefault();
    closeDetail(true);
  }
});
compactDetail?.addEventListener('change', () => closeDetail(true));

function groupFallback(row) {
  return row.groups_scope === 'full' ? '未分组' : row.groups_scope === 'visible' ? '无可见分组' : '分组信息不可见';
}

function proxyLabel(row) {
  return row.proxy_name || (row.proxy_state === 'not_configured' ? '未配置 IP' : '代理信息不可见');
}

function accountStatus(row) {
  if (sectionFor(row) === 'expired' && row.status_category === 'normal') return {category:'expired', label:'已过期'};
  return {category:row.status_category || 'error', label:row.status || '未知'};
}

function pendingLabel(rows) {
  const count = rows.filter(row => scheduleUncertain.has(row.id) || cardBlocked(cardLookups.get(row.id))).length;
  return count ? count+' 个待核对' : '';
}

function sectionHeader(key, rows) {
  const open = openSections.has(key);
  const overlap = key !== 'stopped' && rows.filter(row => row.schedulable === false).length;
  const limited = key === 'error' && rows.filter(row => row.status_category === 'limited').length;
  return '<tr class="section-header"><td colspan="8"><button type="button" data-fold="'+key+
    '" aria-expanded="'+open+'"><span class="section-label"><span class="section-toggle" aria-hidden="true"></span>'+
    foldLabels.get(key)+'<span class="section-count">'+rows.length+'</span>'+
    '<span class="section-action">'+(open ? '收起' : '展开')+'</span>'+
    (limited ? '<span class="section-note">含 '+limited+' 个限流</span>' : '')+
    (overlap ? '<span class="section-note">其中 '+overlap+' 个调度停止</span>' : '')+
    '<span class="section-pending">'+pendingLabel(rows)+'</span></span></button></td></tr>';
}

el('rows').addEventListener('click', event => {
  const key = event.target.closest('button[data-fold]')?.dataset.fold;
  if (!foldLabels.has(key)) return;
  if (openSections.has(key)) openSections.delete(key);
  else openSections.add(key);
  saveSections();
  render();
});

function renderAccountRows(shown, filtered) {
  // Folds are exclusive. Independent diagnostics can still find an expired, stopped account.
  const sections = new Map([...foldLabels.keys()].map(key => [key, []]));
  const rest = [];
  for (const row of shown) {
    const section = !filtered && sections.get(sectionFor(row));
    (section || rest).push(row);
  }
  let hidden = 0;
  const html = [];
  for (const [key, rows] of sections) {
    if (!rows.length) continue;
    const folded = !openSections.has(key);
    if (folded) hidden += rows.length;
    html.push(sectionHeader(key, rows));
    for (const row of rows) html.push(renderRow(row, folded));
  }
  for (const row of rest) html.push(renderRow(row, false));
  const focused = document.activeElement?.dataset;
  const body = el('rows');
  body.innerHTML = html.join('') || '<tr><td colspan="8" class="empty">没有匹配的账号</td></tr>';
  if (foldLabels.has(focused?.fold)) body.querySelector('[data-fold="'+focused.fold+'"]')?.focus({preventScroll:true});
  if (focused?.viewAccount && /^\d+$/.test(focused.viewAccount)) {
    body.querySelector('[data-view-account="'+focused.viewAccount+'"]')?.focus({preventScroll:true});
  }
  return hidden;
}

function renderRow(account, hidden) {
  const expired = expiryStates.get(account.id) === 'expired';
  const {category, label} = accountStatus(account);
  const status = statusPill(category, label);
  const groups = (account.groups || []).map(group => '<span class="group">'+esc(group)+'</span>').join('')
    || '<span class="muted">'+groupFallback(account)+'</span>';
  const proxyTime = account.proxy_name
    ? '<small class="remaining '+(proxyExpiring(account)?'danger':'')+'">'+esc(remaining(account))+'</small>' : '';
  return '<tr'+(hidden?' hidden':'')+'><td class="identity">'+accountName(account)+accountEmail(account)+
    '<small>IP：'+esc(proxyLabel(account))+'</small>'+proxyTime+accountParameters(account)+'</td>'+
    '<td class="schedule-cell">'+scheduleControl(account)+tuningResume(account)+'</td><td class="status-cell">'+status+'</td><td><div class="groups">'+groups+
    '</div></td><td>'+quotaCell(account)+resetCardControl(account)+'</td><td class="expiry '+(expiryStates.has(account.id)?'danger':'')+'">'+
    esc(expiry(account))+(expired && category !== 'expired' ? '<br>已过期' : '')+
    '</td><td class="rate-column">'+cacheRateCell(account)+'</td><td class="rate-column">'+overloadRateCell(account)+'</td></tr>';
}

function render() {
  if (!updated) return;
  updateExpiryStates();
  el('total').textContent = accounts.length;
  renderOverview();
  for (const [id, status] of Object.entries({
    stopped:'stopped', abnormal:'error', limited:'limited', expiring:'expiring', expired:'expired'
  })) {
    el(id).textContent = accounts.filter(account => matchesStatus(account, status)).length;
  }
  const problems = accounts.filter(account => matchesStatus(account, 'problem')).length;
  el('problem-count').textContent = problems ? problems+' 个账号需关注' : '暂无问题账号';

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
  const filtered = Boolean(query || group || status);
  const linked = requestedAccount && shown.find(item => item.id === requestedAccount);
  if (linked) openSections.add(sectionFor(linked));
  if (selectedAccount !== null) {
    const row = shown.find(item => item.id === selectedAccount);
    if (!row || (!filtered && !openSections.has(sectionFor(row)))) closeDetail();
    else renderDetail(row);
  }
  const hidden = renderAccountRows(shown, filtered);
  if (linked) {
    // A link from another page opens this account once; later refreshes leave the view alone.
    requestedAccount = null;
    selectedAccount = linked.id;
    renderDetail(linked);
    detail.show();
  }
  if (cardObserver) {
    cardObserver.disconnect();
    visibleCards.clear();
    for (const count of el('rows').querySelectorAll('[data-card-count]')) cardObserver.observe(count);
  }
  el('meta').dataset.warning = String(Boolean(warning));
  const summary = hidden && hidden === accounts.length
    ? '共 '+accounts.length+' 个账号 · 全部已折叠'
    : '显示 '+(shown.length-hidden)+' / '+accounts.length+(hidden ? ' · 已折叠 '+hidden+' 个' : '');
  el('meta').textContent = summary+' · 更新于 '+
    sampleFormatter.format(Date.parse(updated))+' · 每小时自动刷新'+(warning?' · '+warning:'');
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
  if (requestedGroup) {
    const target = new URL(link.href);
    target.searchParams.set('tuning_group', requestedGroup);
    link.href = target.href;
  }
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
let dailyExpiresAt = Infinity;
let expiryTimer;
let timer;
let nextRefresh = 0;
let pollDelay = pollInterval;
let loading = false;
let inFlightRead = null;
let loginRequired = false;

function refreshAccounts(force = false, polling = false) {
  if (!inFlightRead) {
    inFlightRead = readAccounts(force, polling).finally(() => { inFlightRead = null; });
  }
  return inFlightRead;
}

async function refreshAfterChange() {
  // A read started before the write can still return the old ticket or hold.
  if (inFlightRead) await inFlightRead;
  if (!loginRequired) await refreshAccounts();
}

function applySnapshot(snapshot, serverDate, readRevision = scheduleRevision, forceCardRead = false) {
  if (requestedGroup && String(snapshot.tuning_group_id) !== requestedGroup) {
    discardSnapshot('调参分组与所选分组不匹配，请返回账号首页重新选择');
    nextRefresh = Date.now() + retryInterval;
    return;
  }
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
  if (currentOperator !== snapshot.current_operator) {
    tuningReviewConflict = null;
    closeDetail();
  }
  currentOperator = snapshot.current_operator;
  schedulingEnabled = snapshot.scheduling_enabled === true;
  sitePriorityEnabled = snapshot.manual_priority_enabled === true;
  if (!sitePriorityEnabled) sitePriorityView = null;
  timedRestEnabled = snapshot.manual_rest_enabled === true;
  if (!timedRestEnabled) timedRestView = null;
  siteConfigEnabled = snapshot.manual_config_enabled === true;
  sitePriorityReason = snapshot.manual_priority_reason || '';
  siteConfigReason = snapshot.manual_config_reason || '';
  timedRestReason = snapshot.manual_rest_reason || '';
  scheduleReadonlyReason = snapshot.scheduling_readonly_reason || snapshot.schedule_store_error || '';
  renderTuningGroup(snapshot);
  showTuningControls(snapshot.tuning_health, snapshot.tuning_review, snapshot.tuning_reviews);
  const previouslyAuthorized = canReviewCards;
  canReviewCards = (snapshot.reset_card_receipts_enabled ?? snapshot.reset_cards_enabled) === true;
  cardReadonlyReason = snapshot.reset_cards_readonly_reason || snapshot.reset_card_store_error ||
    (snapshot.reset_cards_enabled === true ? '' : '当前登录身份未获用卡授权');
  const access = el('action-access');
  access.textContent = [snapshot.current_operator && '当前操作员 '+snapshot.current_operator,
    schedulingEnabled ? '调度可操作' : '调度只读（'+(scheduleReadonlyReason || '未获授权')+'）',
    canReviewCards && !cardReadonlyReason ? '可使用重置卡（点击即扣 1 张，影子账号请改选母账号）' : '用卡只读（'+(cardReadonlyReason || '未获授权')+'）'
  ].filter(Boolean).join(' · ');
  access.hidden = false;
  if (previouslyAuthorized && !canReviewCards) cardLookups.clear();
  privateAccessPartial = snapshot.private_access_partial === true;
  scheduleReviewAccounts = Array.isArray(snapshot.schedule_review_accounts) ? new Set(snapshot.schedule_review_accounts) : null;
  verifiedPrivateAccounts = new Set(snapshot.verified_private_accounts || []);
  // A later detail read verifies scheduling; it does not deliver a card receipt.
  verifiedScheduleAccounts = new Set(verifiedPrivateAccounts);
  const previousRows = new Map(accounts.map(row => [row.id, row]));
  accounts = snapshot.accounts;
  const visible = new Set(accounts.map(row => row.id));
  const notice = el('schedule-notice');
  const noticeAccount = Number(notice.dataset.account);
  if (!schedulingEnabled || !visible.has(noticeAccount) || scheduleAccessDeferred(noticeAccount)) {
    notice.hidden = true;
    notice.textContent = '';
  }
  for (const [id, state] of scheduleUncertain) {
    if (!schedulingEnabled || !visible.has(id)) {
      scheduleUncertain.delete(id);
      scheduleRevisions.delete(id);
    } else if (scheduleAccessDeferred(id)) {
      scheduleUncertain.set(id, {request:state.request});
    }
  }
  for (const id of scheduleServerRevisions.keys()) {
    if (!schedulingEnabled || !visible.has(id)) scheduleServerRevisions.delete(id);
  }
  for (const row of accounts) {
    const previous = previousRows.get(row.id);
    const seen = scheduleServerRevisions.get(row.id) || 0;
    const revision = row.schedule_revision || 0;
    const stale = (revision && revision < seen) || (revision <= seen && scheduleRevisions.get(row.id) > readRevision);
    if (previous && schedulingEnabled && !scheduleAccessDeferred(row.id) && stale) {
      for (const key of ['schedulable','status','status_category','healthy']) row[key] = previous[key];
    } else {
      if (revision > seen) scheduleServerRevisions.set(row.id, revision);
      const local = scheduleUncertain.get(row.id);
      if (row.schedule_operation_id && local?.serverId !== row.schedule_operation_id) {
        // Keep the browser's original nonce until its possibly delayed POST is accounted for.
        scheduleUncertain.set(row.id, {request:local?.request || row.schedule_operation_id, serverId:row.schedule_operation_id});
      }
    }
    if (scheduleUncertain.has(row.id)) markScheduleUnknown(row);
  }
  saveScheduleRequests();
  const operations = snapshot.reset_card_operations || {};
  for (const account of accounts) {
    const previous = cardLookups.get(account.id);
    if (previous?.quota && canReviewCards && (!privateAccessPartial || verifiedPrivateAccounts.has(account.id))) mergeQuota(account, previous.quota);
    const op = operations[account.id];
    if (!canReviewCards || !op || previous?.pending) continue;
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
    else if (privateAccessPartial && !verifiedPrivateAccounts.has(id)) {
      // Remove old receipt text and invalidate late callbacks. Keep only a
      // sent operation's nonce so checking access again cannot spend twice.
      const state = cardLookups.get(id);
      const waitingFor = state.waitingFor || (pendingCardOperation(state.operation) && state.operation.id);
      if (state.querying) {
        state.operation = null;
        state.message = '';
        state.waitingFor = waitingFor;
        state.receiptUnverified = canReviewCards;
        state.receiptRevision = (state.receiptRevision || 0) + 1;
      } else if (waitingFor || state.receiptUnverified) {
        cardLookups.set(id, {waitingFor, receiptUnverified:state.receiptUnverified});
      }
      else cardLookups.delete(id);
    }
  }
  for (const id of queuedCardReads) {
    if (!cardAccounts.has(id)) queuedCardReads.delete(id);
  }
  if (forceCardRead || updated !== snapshot.updated_at) {
    for (const id of cardAccounts) queuedCardReads.add(id);
  }
  updated = snapshot.updated_at;
  warning = [snapshot.warning || (snapshot.stale ? '采集失败，正在显示上次快照' : ''),
    snapshot.private_access_note].filter(Boolean).join(' · ');
  cacheSampled = snapshot.cache_sampled_at || '';
  overloadPending = snapshot.overload_503_pending === true;
  overloadEnabled = snapshot.overload_503_enabled === true;
  overloadSampled = snapshot.overload_503_sampled_at || '';
  nextRefresh = now + (snapshot.stale || age >= monitorRefreshInterval ? retryInterval : monitorRefreshInterval - age);
  // Align Beijing midnight to the server clock, regardless of the browser's time zone.
  const day = 86400000;
  const untilMidnight = day - (sampled + 8 * 3600000) % day;
  dailyExpiresAt = now + untilMidnight - age;
  nextRefresh = dailyExpiresAt > now ? Math.min(nextRefresh, dailyExpiresAt) : now + retryInterval;
  pollDelay = pollInterval;
  render();
  updateVisibleCardCounts();
}

function discardSnapshot(message, forgetAccess = false) {
  closeDetail();
  overviewKey = null;
  el('account-overview').replaceChildren();
  renderTuningGroup({});
  showTuningControls(null, null);
  if (forgetAccess) {
    loginRequired = true;
    clearTimeout(timer);
    scheduleUncertain.clear();
    scheduleRevisions.clear();
    scheduleServerRevisions.clear();
    saveScheduleRequests();
  }
  clearTimeout(expiryTimer);
  clearTimeout(accountBoundaryTimer);
  nextBoundary = Infinity;
  expiryStates.clear();
  accounts = [];
  updated = '';
  expiresAt = 0;
  cacheSampled = '';
  overloadSampled = '';
  overloadPending = false;
  overloadEnabled = false;
  schedulingEnabled = false;
  sitePriorityEnabled = false;
  sitePriorityView = null;
  timedRestEnabled = false;
  timedRestView = null;
  canReviewCards = false;
  cardReadonlyReason = '';
  el('action-access').textContent = '';
  el('action-access').hidden = true;
  cardLookups.clear();
  queuedCardReads.clear();
  visibleCards.clear();
  cardObserver?.disconnect();
  clearTimeout(cardCountTimer);
  el('schedule-notice').hidden = true;
  el('schedule-notice').textContent = '';
  el('search').value = '';
  el('group-filter').replaceChildren(new Option('全部分组', ''));
  el('problem-count').textContent = '数据不可用';
  for (const id of ['total', 'stopped', 'abnormal', 'limited', 'expiring', 'expired']) el(id).textContent = '—';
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
  if (loading || loginRequired || document.hidden) return;
  const remaining = Math.max(0, nextRefresh - Date.now());
  const wait = overloadPending ? Math.min(remaining, pollDelay) : remaining;
  timer = setTimeout(() => refreshAccounts(false, overloadPending && wait < remaining), wait);
}

async function readAccounts(force, polling) {
  const readRevision = scheduleRevision;
  loading = true;
  clearTimeout(timer);
  const refresh = el('refresh');
  refresh.disabled = true;
  try {
    if (requestedGroups.length && (requestedGroups.length !== 1 || !/^[1-9][0-9]{0,17}$/.test(requestedGroup))) {
      throw Error('调参分组无效，请返回账号首页重新选择');
    }
    const url = accountTuningURL(force ? '/api/accounts/refresh' : '/api/accounts');
    const options = {cache:'no-store', redirect:'manual', signal:AbortSignal.timeout(90000)};
    if (force) {
      options.method = 'POST';
      options.headers = {'X-Ops-Token':writeToken};
    }
    const response = await fetch(url, options);
    if (loginRequired) return;
    if (loginExpired(response) || response.status === 403) {
      discardSnapshot('访问已失效，请重新登录后刷新', true);
      return;
    }
    if (response.status === 503 || response.status === 404) discardSnapshot('账号数据暂不可用');
    if (!(response.headers.get('Content-Type') || '').includes('application/json')) throw Error('无法读取账号，请检查登录状态');
    const snapshot = await response.json();
    if (loginRequired) return;
    if (!response.ok) throw Error(snapshot.error || '账号同步失败');
    applySnapshot(snapshot, response.headers.get('Date'), readRevision, force);
  } catch (error) {
    if (loginRequired) return;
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

el('refresh').onclick = () => loginRequired ? location.reload() : refreshAccounts(true);
el('search').oninput = render;
el('group-filter').onchange = render;
document.addEventListener('visibilitychange', () => {
  scheduleRefresh();
  if (!document.hidden && updated && Date.now() >= nextBoundary) render();
  updateVisibleCardCounts();
});
window.addEventListener('pagehide', event => {
  if (event.persisted) discardSnapshot('正在验证访问权限…');
});
window.addEventListener('pageshow', event => {
  if (event.persisted) location.reload();
});
refreshAccounts();
