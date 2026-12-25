(() => {
  const tabs = document.querySelector('.tabs');
  if (!tabs) return;
  const mainAccounts = document.querySelector('meta[name="ops-admin-accounts"]')?.content;
  const tuningURL = path => typeof scopedTuningURL === 'function' ? scopedTuningURL(path) : path;
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
  })[c]);
  const fmt = (n, digits=0) => Number.isFinite(n) ? n.toFixed(digits) : '—';
  const time = seconds => seconds ? new Date(seconds*1000).toLocaleString('zh-CN', {
    month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false
  }) : '—';
  const style = document.createElement('style');
  style.textContent = `
    #quality-panel{container-type:inline-size;font-variant-numeric:tabular-nums;line-height:1.55}
    #quality-panel .head{flex-wrap:wrap;gap:10px}
    #quality-panel .head h2 span{margin-left:10px;font-size:12px;font-weight:500;color:var(--blue)}
    #quality-panel .head p{overflow-wrap:anywhere;white-space:normal}
    #quality-summary,.quality-filters{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:14px 18px}
    #quality-summary{font-size:13px;border-bottom:1px solid var(--line);gap:10px 22px}
    #quality-summary b{font-size:18px;margin-left:5px}
    #quality-summary:empty,#quality-note:empty{display:none}
    #quality-note{padding:9px 18px;font-size:13px;color:var(--amber);background:var(--hub-warning-bg)}
    .quality-filters label{min-width:0;display:flex;align-items:center;gap:7px;color:var(--muted);font-size:13px}
    .quality-filters :is(input,select){font:inherit;background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:7px 9px;min-width:0;max-width:180px}
    .quality-filters input{width:155px}
    .quality-filters span{margin-left:auto;color:var(--muted);font-size:12px}
    #quality-panel table{border-collapse:collapse;width:100%;min-width:0;table-layout:fixed;font-size:13px}
    #quality-panel th,#quality-panel td{padding:12px 10px;border-block:1px solid var(--line);text-align:left;white-space:normal;overflow-wrap:anywhere;vertical-align:middle;color:var(--text)}
    #quality-panel th{padding-block:9px;background:var(--hub-subtle);color:var(--muted);font-size:12px;font-weight:600}
    #quality-panel th:first-child{width:20%}
    #quality-panel th:nth-child(2){width:88px}
    #quality-panel th:nth-child(3){width:82px}
    #quality-panel th:nth-child(4){width:11%}
    #quality-panel th:nth-child(5){width:15%}
    #quality-panel th:nth-child(6){width:13%}
    #quality-panel th:last-child{width:76px}
    #quality-panel :is(td,th):first-child{padding-left:18px}
    #quality-panel small{display:block;color:var(--muted);font-size:12px;margin-top:3px}
    #quality-panel .q-value{font-size:18px;color:var(--blue)}
    #quality-panel .q-empty{color:var(--muted)}
    #quality-panel .q-low{color:var(--amber)}
    #quality-panel .q-priority{display:inline-block;min-width:30px;padding:2px 8px;text-align:center;border-radius:6px;background:var(--hub-accent-bg);color:var(--hub-accent)}
    #quality-panel select.q-priority{width:56px;height:34px;border:1px solid var(--hub-line);font:inherit;font-weight:650;cursor:pointer}
    #quality-panel select.q-priority:is(:hover,:focus-visible){border-color:var(--hub-accent)}
    #quality-panel select.q-priority:disabled{cursor:wait;opacity:.7}
    #quality-panel .q-switch{display:inline-flex;align-items:center;gap:6px;min-height:38px;border:0;padding:0;background:transparent;color:var(--muted);font:inherit;cursor:pointer}
    #quality-panel .q-switch i{display:block;width:36px;height:20px;border-radius:15px;padding:3px;background:var(--hub-muted)}
    #quality-panel .q-switch i:before{content:'';display:block;width:14px;height:14px;border-radius:50%;background:var(--hub-surface)}
    #quality-panel .q-switch[aria-checked=true]{color:var(--hub-success)}
    #quality-panel .q-switch[aria-checked=true] i{background:var(--hub-success)}
    #quality-panel .q-switch[aria-checked=true] i:before{transform:translateX(16px)}
    #quality-panel button:disabled{cursor:not-allowed;opacity:.7}
    #quality-panel .q-feedback{display:block;margin-top:4px;color:var(--hub-success);font-size:12px}
    #quality-panel .q-feedback.warn{color:var(--amber)}
    #quality-panel .q-check{padding:5px;font-size:12px}
    #quality-panel .q-bars{display:flex;align-items:end;height:32px;gap:3px;max-width:145px}
    #quality-panel .q-bars i{border-radius:3px 3px 1px 1px;background:var(--blue);width:8%;min-width:3px}
    #quality-panel .q-bars .q-low{background:var(--amber)}
    #quality-panel .q-bars .q-empty{background:var(--muted)}
    #quality-panel .q-link{padding:7px 9px;font:inherit;background:var(--panel);color:var(--blue);border:1px solid var(--line);border-radius:6px;cursor:pointer}
    #quality-panel .q-link:is(:hover,[aria-expanded=true]){background:var(--hub-accent-bg)}
    #quality-panel .q-details td{background:var(--hub-subtle);padding:15px 18px}
    #quality-panel ol{margin:10px 0 0;padding:0;list-style:none}
    #quality-panel li{display:grid;grid-template-columns:1.25fr 1.4fr 1fr 1.2fr 1fr 1fr;gap:6px 12px;border-top:1px solid var(--line);padding:8px 0}
    #quality-panel li b{color:var(--blue)}
    #quality-panel .pager{flex-wrap:wrap;gap:8px}
    @container (max-width:840px){
      #quality-panel li{grid-template-columns:1fr 1fr}
      #quality-panel table,#quality-panel tbody{display:block}
      #quality-panel thead{display:none}
      #quality-panel tr{display:grid;grid-template-columns:1fr 1fr;border-top:1px solid var(--line);padding:10px 14px;gap:8px}
      #quality-panel td,#quality-panel td:first-child{border:0;padding:0;min-width:0}
      #quality-panel td[data-label]::before{content:attr(data-label);display:block;font-size:12px;color:var(--muted)}
      #quality-panel td:nth-child(7),#quality-panel td[colspan]{grid-column:1/-1}
      #quality-panel td:last-child:not([colspan]){grid-row:1;grid-column:2;justify-self:end}
      #quality-panel td:first-child{align-self:center}
      #quality-panel tr.q-details{background:var(--hub-subtle)}
      #quality-panel .q-link{min-height:42px}
      #quality-panel .quality-filters{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(180px,100%),1fr));gap:8px}
      #quality-panel .quality-filters :is(input,select){max-width:none;width:100%;min-height:40px}
      #quality-panel .quality-filters label{white-space:nowrap}
      .quality-filters span{margin-left:0}
    }
  `;
  document.head.appendChild(style);
  const tab = document.createElement('button');
  tab.className = 'tab';
  tab.textContent = '近 10 条请求的平均 TPS';
  tab.dataset.tab = 'quality-panel';
  tabs.appendChild(tab);
  const panel = document.createElement('section');
  panel.id = 'quality-panel';
  panel.className = 'panel hidden';
  panel.innerHTML = `
    <div class="head"><div><h2>近 10 条请求的平均 TPS<span id="quality-access"></span></h2>
      <p id="quality-message" aria-live="polite">正在读取用量记录</p>
      <small id="quality-coverage"></small></div>
      <button class="q-link" type="button" id="quality-refresh">刷新数据</button></div>
    <div id="quality-note" role="status"></div>
    <div id="quality-summary"></div>
    <div class="quality-filters">
      <label>账号 <input id="quality-search" type="search" placeholder="名称或 ID"></label>
      <label>分组 <select id="quality-group"><option value="">全部分组</option></select></label>
      <label>包含模型 <select id="quality-model"><option value="">全部模型</option></select></label>
      <label>均值 <select id="quality-state"><option value="">全部账号</option>
        <option value="low">低于 20 tok/s</option><option value="normal">至少 20 tok/s</option>
        <option value="empty">无有效样本</option></select></label>
      <label>排序 <select id="quality-sort"><option value="recent">最近请求优先</option>
        <option value="slow">平均 TPS 从低到高</option><option value="fast">平均 TPS 从高到低</option></select></label>
      <span id="quality-filter-count"></span>
    </div>
    <table aria-label="账号调度与最近请求速度"><thead><tr><th>账号 / 分组</th>
      <th>调度</th><th>当前优先级<small>越小越优先</small></th><th>平均 TPS<small>tok/s</small></th>
      <th>单次 TPS<small>较早 → 最新</small></th><th>低于 20 tok/s<small>次数 / 有效样本</small></th>
      <th>最近请求</th><th>详情</th></tr></thead>
      <tbody id="quality-rows"></tbody></table>
    <div class="pager">
      <button id="quality-prev" disabled>上一页</button>
      <span id="quality-info" class="page-info" aria-live="polite"></span>
      <label class="page-jump">跳转 <input id="quality-page" type="number" min="1" value="1" disabled></label>
      <button id="quality-go" disabled>确定</button><button id="quality-next" disabled>下一页</button>
    </div>`;
  tabs.parentElement.appendChild(panel);
  const el = id => panel.querySelector('#quality-'+id);
  const group = el('group'), model = el('model'), state = el('state'), search = el('search'), sort = el('sort');
  const prev = el('prev'), next = el('next'), jump = el('page'), go = el('go'), info = el('info');
  const pageSize = 20;
  let data = null, page = 1, generation = 0, selected = null, pending = null;
  const uncertain = scheduleClient.load();
  let changing = null, feedback = null;
  const band = n => !Number.isFinite(n) ? 'empty' : n < 20 ? 'low' : 'normal';
  const speed = n => Number.isFinite(n) && n < 20 && n.toFixed(2)==='20.00' ? '&lt;20' : fmt(n,2);
  function bars(samples) {
    if (!samples.length) return '—';
    const values = samples.slice().reverse().map(s => s.tps);
    const max = Math.max(20,...values.filter(Number.isFinite));
    const label = values.map(speed).join('、');
    const bars = values.map(n => {
      const height = Number.isFinite(n) ? Math.max(8,Math.round(n/max*100)) : 4;
      return `<i class="q-${band(n)}" style="height:${height}%" title="${speed(n)} tok/s"></i>`;
    }).join('');
    return `<div class="q-bars" role="img" aria-label="单次 TPS 从早到晚 ${label}">${bars}</div>`;
  }
  function details(r) {
    const lines = r.samples.map(s=>`<li>
      <span>${time(s.at)}</span><span>${esc(s.model || '未知模型')}</span>
      <span>输出 ${fmt(s.output)} token</span><span>总耗时 ${fmt(s.duration_ms)} ms</span>
      <span>首字 ${fmt(s.first_ms)} ms</span><b class="q-${band(s.tps)}">${speed(s.tps)} tok/s</b>
    </li>`).join('');
    return `<tr class="q-details"><td colspan="8">
      <strong>最近 ${r.samples.length} 条成功请求 · 最新在前</strong>
      <small>有效 TPS ${r.valid} 条 · 平均首字 ${fmt(r.average_first_ms)} ms。缺失或无效的数值不参与对应平均。</small>
      <ol>${lines}</ol></td></tr>`;
  }
  function scheduleCell(r) {
    const id = Number(r.id);
    const valid = Number.isSafeInteger(id) && id > 0 && String(id) === r.id;
    const enabled = data.scheduling_enabled === true && valid;
    const reason = valid ? data.scheduling_readonly_reason || '当前调度只读' : '账号 ID 无法精确表示';
    if (changing?.schedule === r.id) return '<small role="status">核对中…</small>';
    const disabled = changing !== null || !enabled ? ' disabled' : '';
    if (typeof r.schedulable !== 'boolean' || uncertain.has(id)) {
      return enabled ? `<button type="button" class="q-link q-check" data-schedule="${id}" data-check="read"
        aria-label="核对 ${esc(r.name)} 的调度"${disabled}>核对调度</button>` : '<small>待核对</small>';
    }
    const title = enabled ? (r.schedulable ? '暂停' : '开启')+'该账号所有分组的调度' : reason;
    return `<button type="button" class="q-switch" role="switch" data-schedule="${esc(r.id)}"
      aria-label="${esc(r.name)} #${esc(r.id)} 的账号调度" aria-checked="${r.schedulable}" title="${esc(title)}"${disabled}>
      <i aria-hidden="true"></i>${r.schedulable?'开':'关'}</button>`;
  }
  function canAdjust(r) {
    const id = Number(r.id);
    return data.scheduling_enabled === true && r.schedulable === true && !uncertain.has(id) &&
      Number.isSafeInteger(id) && id > 0 && String(id) === r.id && !r.priority_pending &&
      Number.isInteger(r.priority) && r.priority >= 1 && r.priority <= 4 && /^[a-f0-9]{24}$/.test(r.priority_ref);
  }
  function priorityCell(r) {
    if (changing?.priority === r.id) return '<small role="status">核对中…</small>';
    if (r.priority_pending) return '<small>待核对</small>';
    if (!Number.isSafeInteger(r.priority) || r.priority < 0) return '—';
    if (!canAdjust(r)) {
      const native = /^https?:\/\//.test(mainAccounts || '') && data.scheduling_enabled === true
        ? ' <a href="'+esc(mainAccounts)+'" target="_blank" rel="noopener noreferrer">主站调档</a>' : '';
      return '<b class="q-priority">'+r.priority+'</b>'+native;
    }
    const options = [1,2,3,4].map(n=>'<option value="'+n+'"'+(r.priority===n?' selected':'')+'>'+n+'</option>');
    return `<select class="q-priority" data-priority="${r.id}" aria-label="${esc(r.name)} #${r.id} 的优先级"
      title="选择后立即调档，1 最高，4 最低"${changing !== null?' disabled':''}>${options.join('')}</select>`;
  }
  function render() {
    if (!data) return;
    el('access').textContent = data.scheduling_enabled === true ? '调度开关立即生效，影响所有分组'+
      (data.rows.some(canAdjust) ? ' · 手动调档后仍可自动调参' : '') :
      '调度只读'+(data.scheduling_readonly_reason ? ' · '+data.scheduling_readonly_reason : '');
    el('refresh').disabled = changing !== null;
    const q = search.value.trim().toLowerCase();
    const all = data.rows;
    const rows = all.filter(r=>(!state.value || state.value===band(r.average_tps)) &&
      (!q || (r.name+' '+r.id).toLowerCase().includes(q)) &&
      (!group.value || r.groups.some(g=>g.id===group.value)) &&
      (!model.value || r.samples.some(s=>s.model===model.value)));
    rows.sort((a,b)=>{
      if (sort.value==='fast' || sort.value==='slow') {
        const missing = Number(!a.valid)-Number(!b.valid);
        if (missing) return missing;
        const delta = (a.average_tps-b.average_tps)*(sort.value==='fast'?-1:1);
        if (delta) return delta;
      }
      return (b.samples[0]?.at||0)-(a.samples[0]?.at||0) || a.id.localeCompare(b.id,'en',{numeric:true});
    });
    const pages = Math.max(1,Math.ceil(rows.length/pageSize));
    page = Math.max(1,Math.min(pages,page));
    prev.disabled = page===1;
    next.disabled = page===pages;
    jump.disabled = go.disabled = pages===1;
    jump.max = pages;
    jump.value = page;
    info.textContent = '第 '+page+' / '+pages+' 页 · 每页 20 个账号 · 共 '+rows.length+' 条';
    el('filter-count').textContent = '显示 '+rows.length+' / '+all.length+' 个账号';
    const empty = rows.filter(r=>!r.valid).length;
    el('summary').innerHTML = `<span>可计算均值<b>${rows.length-empty}</b></span>
      <span>满 10 条有效样本<b>${rows.filter(r=>r.valid===10).length}</b></span>
      <span>均值低于 20 tok/s<b class="q-low">${rows.filter(r=>band(r.average_tps)==='low').length}</b></span>
      <span>无有效样本<b>${empty}</b></span>`;
    const visible = rows.slice((page-1)*pageSize,page*pageSize);
    el('rows').innerHTML = visible.map(r=>{
      const open = selected===r.id, recent = r.samples[0];
      const note = feedback?.id === r.id ? `<span class="q-feedback${feedback.warn?' warn':''}" role="status">${esc(feedback.text)}${feedback.review?' <a href="'+esc(tuningURL('/accounts'))+'">前往账号页</a>':''}</span>` : '';
      return `<tr><td><b>${esc(r.name)}</b><small>#${esc(r.id)} · ${r.groups.map(g=>esc(g.name)).join('、') || '分组不可见'}</small>${note}</td>
        <td data-label="调度">${scheduleCell(r)}</td>
        <td data-label="当前优先级">${priorityCell(r)}</td>
        <td data-label="平均 TPS"><b class="q-value q-${band(r.average_tps)}">${speed(r.average_tps)}</b>
          <small>${recent ? '有效 '+r.valid+' / '+r.samples.length+' 条' : '暂无请求'}</small></td>
        <td data-label="单次 TPS · 较早到最新">${bars(r.samples)}</td>
        <td data-label="低于 20 tok/s">${r.valid ? r.slow+' / '+r.valid : '—'}</td>
        <td data-label="最近请求">${time(recent?.at)}<small>${esc(recent?.model || '')}</small></td>
        <td>${recent ? '<button class="q-link" type="button" data-account="'+esc(r.id)+'" aria-expanded="'+open+'">'+(open?'收起':'明细')+'</button>' : '—'}</td></tr>
        ${open && recent ? details(r) : ''}`;
    }).join('') || '<tr><td colspan="8">没有符合筛选条件的账号</td></tr>';
  }
  async function schedule(button) {
    const key = button.dataset.schedule, id = Number(key);
    if (button.disabled || changing !== null || data?.scheduling_enabled !== true ||
        !Number.isSafeInteger(id) || id < 1 || String(id) !== key) return;
    const row = data.rows.find(r=>r.id === key);
    if (!row) return;
    const check = button.dataset.check === 'read';
    let request = uncertain.get(id)?.request, body;
    if (!check) {
      if (uncertain.has(id)) return;
      body = scheduleClient.change(id, row.schedulable);
      if (!body) return;
      request = body.operation_id;
      uncertain.set(id, {request});
      scheduleClient.save(uncertain);
    }
    // An older poll cannot overwrite this operation, even if its response arrives later.
    const current = ++generation;
    pending?.abort();
    pending = null;
    changing = {schedule:key};
    feedback = null;
    render();
    try {
      const response = await scheduleClient.send(id, body, request);
      if (current !== generation) return;
      if (response.status === 401 || response.type === 'opaqueredirect' || response.redirected ||
          (response.status >= 300 && response.status < 400)) {
        expireAccess();
        return;
      }
      const result = await response.json().catch(() => {
        if (response.status === 403 && current === generation) expireAccess();
        throw Error('无法确认调度结果');
      });
      if (current !== generation) return;
      // The site-wide switch returns no per-group hold information.
      const multi = typeof multipleTuningGroups === 'function' && multipleTuningGroups();
      const hold = multi ? '' : scheduleClient.tuningNote(result);
      if (response.status === 403 && result.outcome !== 'rejected') {
        expireAccess();
        return;
      }
      if (scheduleClient.verified(id, response, result)) {
        row.schedulable = result.schedulable;
        if (multi || result.tuning_hold || !result.schedulable) delete row.priority_ref;
        uncertain.delete(id);
        feedback = {id:key, warn:!response.ok, text:(result.error || '调度已确认')+hold};
      } else if (!check && result.outcome === 'not_sent') {
        uncertain.delete(id);
        feedback = {id:key, warn:true, text:result.error || '未更改调度'};
      } else {
        row.schedulable = null;
        feedback = {id:key, warn:true, review:check, text:(check ? '仍未确认，请在账号页核对' : '调度未确认，请核对')+hold};
      }
    } catch {
      if (current !== generation) return;
      row.schedulable = null;
      feedback = {id:key, warn:true, text:'连接中断，请核对调度'};
    } finally {
      if (current === generation) {
        changing = null;
        scheduleClient.save(uncertain);
        render();
        el('rows').querySelector('[data-schedule="'+id+'"]')?.focus?.({preventScroll:true});
      }
    }
  }
  el('rows').addEventListener('change',async e=>{
    const select = e.target, key = select.dataset.priority;
    if (!key || !data || select.disabled || changing !== null) return;
    const row = data.rows.find(r=>r.id === key);
    const target = Number(select.value);
    if (!row || !canAdjust(row) || ![1,2,3,4].includes(target) || target === row.priority) return;
    const current = ++generation;
    pending?.abort();
    pending = null;
    changing = {priority:key};
    feedback = null;
    render();
    try {
      const response = await fetch(tuningURL('/api/accounts/'+key+'/priority'), {
        method:'POST', cache:'no-store', redirect:'manual', signal:AbortSignal.timeout(45000),
        headers:{'Content-Type':'application/json','X-Ops-Token':document.querySelector('meta[name="ops-write-token"]').content},
        body:JSON.stringify({expected:row.priority, priority:target, priority_ref:row.priority_ref})
      });
      if (current !== generation) return;
      if ([401,403].includes(response.status) || response.type==='opaqueredirect' || response.redirected) {
        clear('优先级授权或登录状态已变化，请刷新核对');
        return;
      }
      const result = await response.json();
      if (current !== generation) return;
      if (response.ok && result.id === Number(key) && result.outcome === 'confirmed' && result.priority === target) {
        feedback = {id:key, text:'优先级已确认 '+row.priority+' → '+target};
        row.priority = target;
        row.priority_ref = result.priority_ref;
      } else if ([400,409].includes(response.status)) {
        if (result.outcome === 'conflict' && result.id === Number(key) && [1,2,3,4].includes(result.priority))
          row.priority = result.priority;
        delete row.priority_ref;
        feedback = {id:key, warn:true, text:result.error || '未调档，请刷新核对'};
      } else {
        throw Error('未确认');
      }
    } catch {
      if (current !== generation) return;
      row.priority_pending = true;
      feedback = {id:key, warn:true, text:'优先级未确认，请刷新并核对调参日志', review:true};
    } finally {
      if (current === generation) {
        changing = null;
        render();
        el('rows').querySelector('[data-priority="'+key+'"]')?.focus?.({preventScroll:true});
      }
    }
  });
  el('rows').addEventListener('click',e=>{
    const button = e.target.closest?.('button[data-schedule]') || e.target;
    if (button.dataset.schedule) return schedule(button);
    const id=e.target.dataset.account;
    if (!id || !data) return;
    selected=selected===id?null:id;
    render();
    Array.from(el('rows').querySelectorAll('button')).find(b=>b.dataset.account===id)?.focus({preventScroll:true});
  });
  function change(target) {
    if (!data) return;
    page=Math.floor(Number(target)||1);
    selected=null;
    render();
    panel.scrollIntoView({block:'start'});
  }
  prev.onclick=()=>change(page-1);
  next.onclick=()=>change(page+1);
  go.onclick=()=>change(jump.value);
  jump.onkeydown=e=>{if(e.key==='Enter')change(jump.value);};
  for(const filter of [model,group,state,sort])filter.addEventListener('change',()=>change(1));
  search.addEventListener('input',()=>{page=1;selected=null;render();});
  function options(select,label,pairs) {
    const old=select.value;
    select.innerHTML='<option value="">'+label+'</option>'+Array.from(pairs,([key,name])=>
      `<option value="${esc(key)}">${esc(name)}</option>`).join('');
    select.value=pairs.has(old)?old:'';
    if (old && !select.value) page=1;
  }
  function clear(message) {
    ++generation;
    pending?.abort();
    pending=null;
    data=null;
    changing=feedback=null;
    el('access').textContent='';
    el('refresh').disabled=false;
    selected=null;
    page=jump.value=1;
    info.textContent=el('filter-count').textContent=el('note').textContent=el('coverage').textContent='';
    prev.disabled=next.disabled=jump.disabled=go.disabled=true;
    el('summary').replaceChildren();
    el('rows').replaceChildren();
    search.value=state.value='';
    sort.value='recent';
    for(const [filter,label] of [[model,'全部模型'],[group,'全部分组']])options(filter,label,new Map());
    el('message').textContent=message;
  }
  function forgetAccess() {
    uncertain.clear();
    scheduleClient.save(uncertain);
    clear('访问或调度权限已变化，请重新登录或刷新后核对调度');
  }
  function expireAccess() {
    // The dashboard clears its other protected panels and emits ops-access-expired.
    if (typeof clearDashboardAccess === 'function') clearDashboardAccess();
    else forgetAccess();
  }
  document.addEventListener('ops-access-expired',forgetAccess);
  async function load() {
    if(panel.classList.contains('hidden') || pending || changing !== null)return;
    const current=++generation;
    const controller = pending = new AbortController();
    const timeout = setTimeout(()=>controller.abort(), 25000);
    try {
      const response=await fetch(tuningURL('/api/quality?view=recent-tps'),{cache:'no-store',redirect:'manual',signal:controller.signal});
      if(current!==generation)return;
      if([401,403].includes(response.status)||response.type==='opaqueredirect'){
        expireAccess();return;
      }
      if (response.status===503) {
        const failure=await response.json();
        if(current===generation)clear(failure.error || '采样不可用，已隐藏旧数据');
        return;
      }
      if(!response.ok)throw Error('HTTP '+response.status);
      const result=await response.json();
      if(current!==generation)return;
      if (!Array.isArray(result.rows)) throw Error('invalid sample');
      // Match the account page on access loss. A temporary ledger outage is
      // not a revocation, so retain the nonce for read-only reconciliation.
      if (uncertain.size) {
        const visible = new Set(result.rows.map(r=>r.id));
        for (const id of uncertain.keys()) {
          if (!visible.has(String(id)) || (result.scheduling_enabled !== true && !result.scheduling_unavailable))
            uncertain.delete(id);
        }
        scheduleClient.save(uncertain);
      }
      data=result;
      feedback=null;
      const grouping=new Map(),models=new Map();
      for (const r of data.rows) {
        for (const g of r.groups) grouping.set(g.id,g.name+' #'+g.id);
        for (const s of r.samples) if(s.model) models.set(s.model,s.model);
      }
      options(group,'全部分组',grouping);
      options(model,'全部模型',models);
      el('message').textContent='最近 10 条成功请求含短回复，逐条计算输出 token 数 ÷ 总耗时（秒），取有效值的算术平均。20 tok/s 仅供看板参考。'+
        'TPS 自动调档只看近 1 小时内输出至少 128 个 token 的新样本，每批 10 条中至少 3 条低于 15 tok/s 才触发降档或静置判断。';
      el('coverage').textContent='账号目录 '+time(data.directory_updated_at)+' · 用量 '+time(data.updated_at)+' · 最多回看 '+fmt(data.retention_hours)+' 小时 · 均值不随筛选或顶部时间轴变化。';
      el('note').textContent=data.complete?'':'用量历史尚未完整同步，仅统计已同步的请求。';
      render();
    } catch {
      if(current===generation)clear((controller.signal.aborted?'TPS 数据读取超时':'TPS 数据读取失败')+'，已隐藏旧数据 · '+time(Date.now()/1000));
    } finally {
      clearTimeout(timeout);
      if(pending===controller)pending=null;
    }
  }
  tab.addEventListener('click',()=>{
    document.querySelectorAll('.tab').forEach(item=>item.classList.remove('active'));
    document.querySelectorAll('.panel').forEach(item=>item.classList.add('hidden'));
    tab.classList.add('active');
    panel.classList.remove('hidden');
    load();
  });
  el('refresh').onclick=load;
  setInterval(load,30000);
})();
