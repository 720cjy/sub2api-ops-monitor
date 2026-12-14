(() => {
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[char]);
  const number = (value, digits = 0) => value == null ? '—' : Number(value).toFixed(digits);
  const ratio = value => value == null ? '—' : `${Math.round(value * 100)}%`;
  const tabs = document.querySelector('.tabs');
  if (!tabs) return;

  const style = document.createElement('style');
  style.textContent = `
    .quality-intro{color:var(--muted);margin:0 0 15px}
    .quality-summary{display:flex;flex-wrap:wrap;gap:10px;margin:0 0 16px}
    .quality-summary span{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:8px 12px}
    .quality-note{border:1px solid #66502b;background:#2b2417;color:#f6d79e;border-radius:8px;padding:10px 12px;margin:0 0 16px}
    .quality-table-wrap{overflow:auto}
    .quality-table{width:100%;border-collapse:collapse;min-width:1000px}
    .quality-table th,.quality-table td{padding:10px 9px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
    .quality-table th{color:var(--muted);font-size:12px;white-space:nowrap}
    .quality-table td small{display:block;color:var(--muted)}
    .quality-table details{max-width:270px}
    .quality-table summary{cursor:pointer}
    .quality-table .low{color:var(--red)}
    .quality-table .watch{color:var(--amber)}
    .quality-table .good{color:var(--green)}
    .quality-filters{display:flex;gap:10px;margin:0 0 14px;flex-wrap:wrap}
    .quality-filters select{border:1px solid var(--line);border-radius:7px;background:var(--panel);color:var(--text);padding:8px;max-width:100%}
    .quality-filters label{min-width:0}
    #quality-panel :is(.quality-intro,.quality-summary,.quality-filters,#quality-note){margin:12px 16px}
  `;
  document.head.appendChild(style);

  const tab = document.createElement('button');
  tab.className = 'tab';
  tab.textContent = '账号质量';
  tab.dataset.tab = 'quality-panel';
  tabs.appendChild(tab);

  const panel = document.createElement('section');
  panel.id = 'quality-panel';
  panel.className = 'panel hidden';
  panel.innerHTML = `
    <div class="head"><div><h2>账号质量</h2><p>同时检查同条件账号对比和固定 TPS 底线；所有账号一起变慢也会提示。当前只观察，不自动修改生产分组。</p></div></div>
    <div id="quality-message" class="quality-intro">打开后读取质量数据。</div>
    <div id="quality-floor" class="quality-intro"></div>
    <div id="quality-summary" class="quality-summary"></div>
    <div id="quality-note"></div>
    <div class="quality-filters">
      <label>模型 <select id="quality-model"><option value="">全部模型</option></select></label>
      <label>状态 <select id="quality-state"><option value="">全部状态</option><option>疑似低质量</option><option>待观察</option><option>正常</option><option>数据不足</option></select></label>
    </div>
    <div class="quality-table-wrap"><table class="quality-table"><thead><tr>
      <th>账号</th><th>模型 / 条件</th><th>窗口 / 账号尝试</th><th>稳定性 / 尝试失败率</th>
      <th>首字耗时 P95</th><th>端到端输出 TPS</th><th>速度状态与依据</th>
    </tr></thead><tbody id="quality-rows"></tbody></table></div>
    <div class="pager">
      <button id="quality-prev" disabled>上一页</button>
      <span id="quality-info" class="page-info" aria-live="polite"></span>
      <label class="page-jump">跳转 <input id="quality-page" type="number" min="1" value="1" disabled></label>
      <button id="quality-go" disabled>确定</button>
      <button id="quality-next" disabled>下一页</button>
    </div>
  `;
  tabs.parentElement.appendChild(panel);

  let latest = null;
  const pageSize = 20;
  let page = 1;
  const prev = panel.querySelector('#quality-prev');
  const next = panel.querySelector('#quality-next');
  const jump = panel.querySelector('#quality-page');
  const go = panel.querySelector('#quality-go');
  const info = panel.querySelector('#quality-info');
  const modelSelect = panel.querySelector('#quality-model');
  const stateSelect = panel.querySelector('#quality-state');
  const render = () => {
    if (!latest) return;
    const rows = latest.rows.filter(row =>
      (!modelSelect.value || row.model === modelSelect.value) &&
      (!stateSelect.value || row.state === stateSelect.value));
    const pages = Math.max(1, Math.ceil(rows.length / pageSize));
    page = Math.max(1, Math.min(pages, page));
    prev.disabled = page === 1;
    next.disabled = page === pages;
    jump.disabled = go.disabled = pages === 1;
    jump.max = pages;
    jump.value = page;
    info.textContent = '第 '+page+' / '+pages+' 页 · 每页 20 条 · 共 '+rows.length+' 条';
    const visible = rows.slice((page - 1) * pageSize, page * pageSize);
    panel.querySelector('#quality-rows').innerHTML = visible.length ? visible.map(row => {
      const m = row.metrics;
      const failures = Object.values(m.errors || {}).reduce((sum, count) => sum + count, 0);
      const stateClass = row.state === '疑似低质量' ? 'low' : row.state === '待观察' ? 'watch' : row.state === '正常' ? 'good' : '';
      const ttft = `${number(m.ttft_p95_ms)} ms`;
      const speed = m.speed_median_tps == null ? '不可计算' : `${number(m.speed_median_tps, 1)} tok/s`;
      const reason = row.reasons.length ? row.reasons.join('；') : row.state === '数据不足' ?
        '有效样本或可比账号不足' : row.absolute_tps_checked && row.speed_ratio == null && row.ttft_ratio == null ?
        '固定 TPS 底线达标；同组对比样本不足' : '未持续触发退化条件';
      return `<tr>
        <td>${escapeHtml(row.account_name)}<small>ID ${escapeHtml(row.account_id)}</small></td>
        <td>${escapeHtml(row.model)}<small>${row.model === '—' ? '无请求' : row.stream === true ? '流式' : row.stream === false ? '非流式' : '流式类型未知'} · ${escapeHtml(row.service_tier)}</small></td>
        <td>${escapeHtml(row.window)} · ${m.requests}<small>成功 ${m.successes} · 首字样本 ${m.ttft_samples} · TPS 样本 ${m.speed_samples}</small></td>
        <td>${!latest.stability_complete ? '覆盖不完整' : m.high_failure_rate ? '<strong class="low">高失败率</strong>' : failures ? '有失败' : m.attempts_with_outcome ? '未观察到失败' : '数据不足'}<small>${failures} / ${m.attempts_with_outcome} · ${m.failure_rate_percent == null ? '—' : `${number(m.failure_rate_percent, 1)}%`}</small><small>${escapeHtml(Object.entries(m.errors || {}).map(([key, value]) => `${key} ${value}`).join(' · ') || '—')}</small></td>
        <td>${ttft}<small>同组 ${number(row.peer_ttft_p95_ms)} ms · 比值 ${ratio(row.ttft_ratio)}</small></td>
        <td>${speed}<small>同组 ${number(row.peer_speed_median_tps, 1)} tok/s · 比值 ${ratio(row.speed_ratio)}</small></td>
        <td><strong class="${stateClass}">${escapeHtml(row.state)}</strong><details><summary>查看依据</summary>${escapeHtml(reason)}<br>仅观察；不会自动摘除。</details></td>
      </tr>`;
    }).join('') : '<tr><td colspan="7">没有符合筛选条件的账号</td></tr>';
  };
  function changePage(target) {
    if (!latest) return;
    page = Math.floor(Number(target) || 1);
    render();
    panel.scrollIntoView({block:'start'});
  }
  prev.onclick = () => changePage(page - 1);
  next.onclick = () => changePage(page + 1);
  go.onclick = () => changePage(jump.value);
  jump.onkeydown = event => { if (event.key === 'Enter') changePage(jump.value); };
  modelSelect.addEventListener('change', () => changePage(1));
  stateSelect.addEventListener('change', () => changePage(1));

  let generation = 0;
  function clearQuality(message) {
    ++generation;
    latest = null;
    page = jump.value = 1;
    info.textContent = '';
    prev.disabled = next.disabled = go.disabled = jump.disabled = true;
    for (const id of ['quality-floor','quality-summary','quality-note','quality-rows'])
      panel.querySelector('#'+id).replaceChildren();
    modelSelect.replaceChildren(new Option('全部模型', ''));
    panel.querySelector('#quality-message').textContent = message;
  }
  document.addEventListener('ops-access-expired', () => clearQuality('访问已失效，请重新登录后刷新'));

  async function loadQuality() {
    if (panel.classList.contains('hidden')) return;
    const current = ++generation;
    try {
      const response = await fetch('/api/quality', {cache:'no-store', redirect:'manual'});
      if (current !== generation) return;
      if ([401, 403].includes(response.status) || response.type === 'opaqueredirect') {
        clearQuality('访问已失效，请重新登录后刷新');
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const result = await response.json();
      if (current !== generation) return;
      latest = result;
      const coverage = latest.coverage;
      const states = latest.states;
      panel.querySelector('#quality-message').textContent =
        `用量数据：${latest.source?.state === 'ok' ? '已同步' : '异常或不可用'} · 判定模式：${latest.mode} · 统计窗口：最近 72 小时，样本不足时显示最近 7 天`;
      panel.querySelector('#quality-floor').textContent =
        `固定 TPS 底线（每档至少 ${latest.minimum_absolute_samples} 条）：${latest.absolute_tps_floors.map(item => `${item.output_tokens} token ≥ ${item.minimum_tps} tok/s`).join(' · ')}`;
      panel.querySelector('#quality-summary').innerHTML = `
        <span>留存窗口内已关联客户请求（最多 ${Math.min(168, latest.retention_hours)} 小时）：成功 ${latest.client_requests.successes} / ${latest.client_requests.requests} · 失败 ${latest.client_requests.failures}</span>
        <span>缺少请求 ID 的记录 ${latest.client_requests.unlinked_records}</span>
        <span>账号尝试 ${coverage.request_logs}</span>
        <span>输出 token 字段 ${coverage.output_tokens}</span>
        <span>可测输出 TPS ${coverage.measured_speed}</span>
        <span>疑似低质量 ${states['疑似低质量']}</span>
        <span>待观察 ${states['待观察']}</span>
        <span>数据不足 ${states['数据不足']}</span>`;
      const note = latest.source?.state !== 'ok' ?
        '用量接口同步异常，暂不判定账号质量。' : !latest.assessment_ready ?
        '历史用量正在加载或加载失败，暂不判定账号质量。' : coverage.request_logs === 0 ?
        '最近 7 天没有用量记录，暂时无法判断账号质量。' : coverage.measured_speed === 0 ?
        '用量记录缺少输出 token、总耗时，或输出不足 10 token，输出 TPS 不可计算。' : latest.ops_source?.state !== 'ok' ?
        '请求错误日志同步异常，失败统计可能不完整。' : latest.ops_history?.state !== 'ok' ?
        '请求错误历史正在加载，失败统计可能不完整。' : '';
      panel.querySelector('#quality-note').innerHTML = note ? `<div class="quality-note">${note}质量模块不会自动摘除账号。</div>` : '';
      const selected = modelSelect.value;
      const models = [...new Set(latest.rows.map(row => row.model).filter(model => model !== '—'))].sort();
      modelSelect.innerHTML = '<option value="">全部模型</option>' + models.map(model => `<option value="${escapeHtml(model)}">${escapeHtml(model)}</option>`).join('');
      modelSelect.value = models.includes(selected) ? selected : '';
      if (selected && !modelSelect.value) page = 1;
      render();
    } catch (error) {
      if (current !== generation) return;
      panel.querySelector('#quality-message').textContent = `质量数据读取失败：${error.message}`;
    }
  }

  tab.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach(item => item.classList.remove('active'));
    document.querySelectorAll('.panel').forEach(item => item.classList.add('hidden'));
    tab.classList.add('active');
    panel.classList.remove('hidden');
    loadQuality();
  });
  setInterval(loadQuality, 30000);
})();
