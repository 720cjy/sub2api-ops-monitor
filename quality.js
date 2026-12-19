(() => {
  const tabs = document.querySelector('.tabs');
  if (!tabs) return;
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
  })[c]);
  const fmt = (n, digits=0) => Number.isFinite(n) ? n.toFixed(digits) : '—';
  const percent = fraction => Number.isFinite(fraction) ? fmt(fraction*100, 1)+'%' : '—';
  const rate = (n, total) => total ? percent(n/total) : '—';
  const time = seconds => seconds ? new Date(seconds*1000).toLocaleString('zh-CN', {
    month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false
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
    #quality-panel th:nth-child(2){width:13%}
    #quality-panel th:nth-child(3){width:17%}
    #quality-panel th:nth-child(4){width:15%}
    #quality-panel th:nth-child(6){width:78px}
    #quality-panel :is(td,th):first-child{padding-left:18px}
    #quality-panel small{display:block;color:var(--muted);font-size:12px;margin-top:3px}
    #quality-panel .q-risk{color:var(--red)}
    #quality-panel .q-gain{color:var(--green)}
    #quality-panel .q-watch{color:var(--amber)}
    #quality-panel .q-link{padding:7px 9px;font:inherit;background:var(--panel);color:var(--blue);border:1px solid var(--line);border-radius:6px;cursor:pointer}
    #quality-panel .q-link:is(:hover,[aria-expanded=true]){background:var(--hub-accent-bg)}
    #quality-panel .q-tag{font-size:12px;font-weight:600}
    #quality-panel .q-details td{background:var(--hub-subtle);padding:15px 18px}
    #quality-panel h3{font-size:13px;margin:12px 0 6px}
    #quality-panel .q-pair{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,310px),1fr));gap:10px}
    #quality-panel .q-box{border:1px solid var(--line);border-radius:8px;padding:12px;background:var(--panel);min-width:0}
    #quality-panel .q-box p{margin:5px 0}
    #quality-panel .q-evidence{padding-block:9px;border-top:1px solid var(--line)}
    #quality-panel .q-evidence:first-of-type{border-top:none}
    #quality-panel .pager{flex-wrap:wrap;gap:8px}
    @container (max-width:840px){
      #quality-panel table,#quality-panel tbody{display:block}
      #quality-panel thead{display:none}
      #quality-panel tr{display:grid;grid-template-columns:1fr 1fr;border-top:1px solid var(--line);padding:10px 14px;gap:8px}
      #quality-panel td,#quality-panel td:first-child{border:0;padding:0;min-width:0}
      #quality-panel td[data-label]::before{content:attr(data-label);display:block;font-size:12px;color:var(--muted)}
      #quality-panel td:nth-child(5),#quality-panel td[colspan]{grid-column:1/-1}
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
  tab.textContent = '账号质量';
  tab.dataset.tab = 'quality-panel';
  tabs.appendChild(tab);
  const panel = document.createElement('section');
  panel.id = 'quality-panel';
  panel.className = 'panel hidden';
  panel.innerHTML = `
    <div class="head"><div><h2>账号质量<span>仅供参考 · 不执行操作</span></h2>
      <p id="quality-message" aria-live="polite">正在读取账号质量</p>
      <small id="quality-coverage"></small></div>
      <button class="q-link" type="button" id="quality-refresh">刷新质量</button></div>
    <div id="quality-note" role="status"></div>
    <div id="quality-summary"></div>
    <div class="quality-filters">
      <label>账号 <input id="quality-search" type="search" placeholder="名称或 ID"></label>
      <label>分组 <select id="quality-group"><option value="">全部分组</option></select></label>
      <label>模型 <select id="quality-model"><option value="">全部模型</option></select></label>
      <label>建议 <select id="quality-state"><option value="">全部建议</option></select></label>
      <span id="quality-filter-count"></span>
    </div>
    <table aria-label="账号调度参考"><thead><tr><th>账号 / 分组</th><th>并发建议</th><th>尝试失败 / 503 过载<br>最近完整 3 小时</th><th>近 24 小时失败<br>速度状态</th><th>判断与依据</th><th>详情</th></tr></thead>
      <tbody id="quality-rows"></tbody></table>
    <div class="pager">
      <button id="quality-prev" disabled>上一页</button>
      <span id="quality-info" class="page-info" aria-live="polite"></span>
      <label class="page-jump">跳转 <input id="quality-page" type="number" min="1" value="1" disabled></label>
      <button id="quality-go" disabled>确定</button><button id="quality-next" disabled>下一页</button>
    </div>`;
  tabs.parentElement.appendChild(panel);
  const el = id => panel.querySelector('#quality-'+id);
  const group = el('group'), model = el('model'), state = el('state'), search = el('search');
  const prev = el('prev'), next = el('next'), jump = el('page'), go = el('go'), info = el('info');
  const pageSize = 20;
  let data = null, page = 1, generation = 0, selected = null;
  let pending = null;
  const tone = action => ({'复核移组':'q-risk','建议降并发':'q-watch','建议升并发':'q-gain',
    '先补容量':'q-watch','排查异常':'q-watch','排查共性':'q-watch'})[action] || '';
  const conditions = s => [s.stream===true?'流式':s.stream===false?'非流式':'流式未知',s.tier,s.effort]
    .filter(v=>v && v!=='unknown').map(esc).join(' · ');
  const capacity = cap => !cap ? '' : cap.backups==null ? esc(cap.reason) :
    `最少 ${fmt(cap.backups)} 个健康备用号（需 ${fmt(cap.minimum)} 个） · 可用并发 ${fmt(cap.spare)}，含余量需 ${fmt(cap.required)}`;
  const pair = (windows, format) => windows.map(format).join(' → ');
  const finalImpact = w => w.finals ? fmt(w.impacted)+'/'+fmt(w.finals)+'（'+rate(w.impacted,w.finals)+'）' : '—';
  function details(r) {
    const hours = data.coverage_hours;
    const ready = Number.isFinite(hours) && hours > 0;
    const recent = ready ? '最近 '+fmt(Math.min(72,hours))+' 小时' : '用量尚未完整同步';
    const background = hours>=168 ? '7 天内' : fmt(hours)+' 小时内';
    const windowBoxes = r.windows.map((w,i)=>{
      const load = r.load[i] || {};
      const errors = Object.entries(w.errors).map(([key,value])=>esc(key)+' '+fmt(value)).join(' · ');
      return `<div class="q-box"><b>${i?'最近一窗':'前一窗'} · ${time(data.review.start+i*10800)} – ${time(data.review.start+(i+1)*10800)}</b>
        <p>失败 ${fmt(w.failed)}/${fmt(w.total)}（${rate(w.failed,w.total)}） · 503 过载 ${fmt(w.overloaded)}/${fmt(w.total)}（${rate(w.overloaded,w.total)}）</p>
        <small>${errors || (w.failed ? '失败类型未归类' : w.total ? '未观察到失败' : '暂无尝试')} · 末次过载且最终失败 ${finalImpact(w)} · 重试成功前失败 ${fmt(w.recovered)} 次 · 未归属 ${fmt(w.unknown)} 次</small>
        <small>满载且排队 ${load.samples ? fmt(load.full)+'/'+fmt(load.samples)+' 次（'+rate(load.full,load.samples)+'）' : '—'} · 峰值需求 ${load.samples ? fmt(load.peak) : '—'} · 最少 ${fmt(data.review.min_samples)} 次采样</small></div>`;
    }).join('');
    const groups = r.groups.map(g=>`<div class="q-box"><b>${esc(g.name)} · #${esc(g.id)}</b>
      <p class="${g.review?'q-risk':''}">${esc(g.reason || '暂无移组建议')}</p>
      ${g.windows.length?`<small>前窗 → 最近一窗 · 过载 ${pair(g.windows,w=>w.total ? fmt(w.overloaded)+'/'+fmt(w.total) : '—')} · 末次过载且最终失败 ${pair(g.windows,finalImpact)}</small>`:''}
      ${g.capacity?'<p>'+capacity(g.capacity)+'</p>':''}
      ${g.conditions.map(c=>`<div class="q-evidence">${esc(c.model)} · ${conditions(c)}
        <small>过载率 ${pair(c.windows,w=>rate(w.overloaded,w.total))} · 对照中位数 ${pair(c.windows,w=>percent(w.median))} · 对照账号 ${pair(c.windows,w=>fmt(w.peers))}</small></div>`).join('')}</div>`).join('');
    const speeds = r.speeds.filter(s=>s.model!=='—').map(s=>{
      const m=s.recent_metrics;
      const label=r.groups.find(g=>g.id===s.group_id)?.name || '未归属';
      const sample = s.speed_bucket_min_tokens;
      return `<div class="q-evidence"><b>${esc(label)} · ${esc(s.model)}</b> · ${conditions({stream:s.stream,tier:s.service_tier,effort:s.reasoning_effort})} · ${esc(s.state)}
        <small>${fmt(m.requests)} 次 · 首字 P95 ${fmt(m.ttft_p95_ms)} ms · 全量 TPS ${fmt(m.speed_median_tps,1)}${ready && hours>72?' · '+background+' '+fmt(s.week_requests)+' 次，TPS '+fmt(s.week_speed,1):''}</small>
        ${sample!=null?`<small>同长度档（起点 ${fmt(sample)} token）TPS ${fmt(s.speed_bucket_median_tps,1)} / 对照 ${fmt(s.peer_speed_median_tps,1)} · 比值 ${percent(s.speed_ratio)} · ${fmt(s.speed_peer_count)} 个对照号</small>`:''}
        <small>${s.reasons.map(esc).join(' · ')}</small></div>`;
    }).join('');
    return `<tr class="q-details"><td colspan="6">
      <b>${esc(r.name)} · ${esc(r.reason)}</b>
      <small>本配置观察起点 ${time(r.since)} · 目录观测并发变更 ${time(r.observed)} · 系统调参回读 ${time(r.verified)} · 并发影响该账号的所有分组</small>
      ${r.capacity?'<p>'+capacity(r.capacity)+'</p>':''}
      <small>近 24 小时失败率 · 每 6 小时一段，从早到晚　${data.review.daily_ready?pair(r.trend,w=>rate(w.failed,w.total)):'数据未完整同步'}</small>
      <h3>两个完整窗口</h3><div class="q-pair">${windowBoxes || '尚无完整数据'}</div>
      <h3>分组与模型</h3><div class="q-pair">${groups || '分组不可见'}</div>
      <h3>速度依据 · ${recent}</h3>${speeds || '暂无可测样本'}
    </td></tr>`;
  }
  function render() {
    if (!data) return;
    const q = search.value.trim().toLowerCase();
    const all = data.review.rows;
    const rows = all.filter(r=>(!state.value || state.value===r.action) &&
      (!q || (r.name+' '+r.id).toLowerCase().includes(q)) &&
      (!group.value || r.groups.some(g=>g.id===group.value)) &&
      (!model.value || r.speeds.some(s=>s.model===model.value && (!group.value || s.group_id===group.value)) ||
       r.groups.some(g=>(!group.value || g.id===group.value) && g.conditions.some(c=>c.model===model.value))));
    const pages = Math.max(1,Math.ceil(rows.length/pageSize));
    page = Math.max(1,Math.min(pages,page));
    prev.disabled = page===1;
    next.disabled = page===pages;
    jump.disabled = go.disabled = pages===1;
    jump.max = pages;
    jump.value = page;
    info.textContent = '第 '+page+' / '+pages+' 页 · 每页 20 个账号 · 共 '+rows.length+' 条';
    el('filter-count').textContent = '显示 '+rows.length+' / '+all.length+' 个账号';
    el('summary').innerHTML = ['复核移组','建议降并发','建议升并发','先补容量','继续采样'].map(action=>
      `<span>${action}<b class="${tone(action)}">${rows.filter(r=>r.action===action).length}</b></span>`).join('')+
      `<span>高失败率<b class="q-risk">${data.review.daily_ready ? rows.filter(r=>r.unstable).length : '—'}</b></span>`;
    const visible = rows.slice((page-1)*pageSize,page*pageSize);
    el('rows').innerHTML = visible.map(r=>{
      const w = r.windows[1], d=r.daily, open=selected===r.id;
      return `<tr><td><b>${esc(r.name)}</b><small>#${esc(r.id)} · ${r.groups.map(g=>esc(g.name)).join('、') || '分组不可见'}</small></td>
        <td data-label="并发建议"><b class="${tone(r.action)}">${fmt(r.current)}${r.target!=null?' → '+fmt(r.target):''}</b><small>${r.target==null?'无新目标':'当前 → 建议'}</small></td>
        <td data-label="最近完整 3 小时">${w?`失败 ${rate(w.failed,w.total)}<small>过载 ${rate(w.overloaded,w.total)} · ${fmt(w.total)} 次尝试</small>`:'待采集'}</td>
        <td data-label="近 24 小时失败">${!data.review.daily_ready?'未完整同步':d.total?fmt(d.failed)+'/'+fmt(d.total)+' · '+rate(d.failed,d.total):'无尝试'}<small>速度${esc(r.speed)}</small>
          ${r.unstable && data.review.daily_ready?'<strong class="q-risk">高失败率</strong>':''}</td>
        <td><span class="q-tag ${tone(r.action)}">${esc(r.action)}</span><small>${esc(data.review.warning?'等待数据就绪':r.reason)}</small></td>
        <td><button class="q-link" type="button" data-account="${esc(r.id)}" aria-expanded="${open}">${open?'收起':'依据'}</button></td></tr>${open?details(r):''}`;
    }).join('') || '<tr><td colspan="6">没有符合筛选条件的账号</td></tr>';
  }
  el('rows').addEventListener('click',e=>{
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
  for(const filter of [model,group,state])filter.addEventListener('change',()=>change(1));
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
    selected=null;
    page=jump.value=1;
    info.textContent=el('filter-count').textContent=el('note').textContent=el('coverage').textContent='';
    prev.disabled=next.disabled=jump.disabled=go.disabled=true;
    el('summary').replaceChildren();
    el('rows').replaceChildren();
    search.value='';
    for(const [filter,label] of [[model,'全部模型'],[group,'全部分组'],[state,'全部建议']])options(filter,label,new Map());
    el('message').textContent=message;
  }
  document.addEventListener('ops-access-expired',()=>clear('访问已失效，请重新登录后刷新'));
  async function load() {
    if(panel.classList.contains('hidden') || pending)return;
    const current=++generation;
    const controller = pending = new AbortController();
    const timeout = setTimeout(()=>controller.abort(), 25000);
    try {
      const response=await fetch('/api/quality?view=accounts',{cache:'no-store',redirect:'manual',signal:controller.signal});
      if(current!==generation)return;
      if([401,403].includes(response.status)||response.type==='opaqueredirect'){
        clear('访问已失效，请重新登录后刷新');return;
      }
      if (response.status===503) {
        const failure=await response.json();
        if(current===generation)clear(failure.error || '采样不可用，已隐藏旧建议');
        return;
      }
      if(!response.ok)throw Error('HTTP '+response.status);
      const result=await response.json();
      if(current!==generation)return;
      data=result;
      const grouping=new Map(),models=new Map(),states=new Map(),speeds=new Map();
      for(const s of data.rows) {
        if(s.model!=='—')models.set(s.model,s.model);
        if(!speeds.has(s.account_id))speeds.set(s.account_id,[]);
        speeds.get(s.account_id).push(s);
      }
      for(const r of data.review.rows){
        r.speeds=speeds.get(r.id)||[];
        states.set(r.action,r.action);
        for(const g of r.groups){
          grouping.set(g.id,g.name+' #'+g.id);
          for(const c of g.conditions)models.set(c.model,c.model);
        }
      }
      options(group,'全部分组',grouping);
      options(model,'全部模型',models);
      options(state,'全部建议',states);
      const v=data.review;
      const clients=data.client_requests;
      el('coverage').textContent=clients && v.daily_ready ?
        `全部可见账号 · 近 ${data.retention_hours>=168?'7 天':fmt(data.retention_hours)+' 小时'}已关联客户请求 ${fmt(clients.requests)} 条（成功 ${fmt(clients.successes)}，失败 ${fmt(clients.failures)}） · 未关联记录 ${fmt(clients.unlinked_records)} 条` : '';
      el('message').textContent=`独立窗口 · ${time(v.start)} – ${time(v.end)} · 每 3 小时至少 300 次尝试 · 更新于 ${time(data.generated_at)}`;
      el('note').textContent=[v.warning,v.load_note,v.unlinked?'缺少请求关联 '+v.unlinked+' 条':''].filter(Boolean).join(' · ');
      render();
    } catch {
      if(current===generation)clear((controller.signal.aborted?'质量数据读取超时':'质量数据读取失败')+'，已隐藏旧建议 · '+time(Date.now()/1000));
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
