(() => {
  const status = document.getElementById('pool-status');
  const table = document.getElementById('pool-groups');
  const rows = document.getElementById('pool-rows');
  const format = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'medium'
  });
  const time = value => Number.isFinite(Date.parse(value)) ? format.format(Date.parse(value)) : '—';
  const token = document.querySelector('meta[name="ops-write-token"]')?.content;
  const pending = document.getElementById('pending-operations');
  const pendingRows = document.getElementById('pending-rows');
  const pendingMessage = document.getElementById('pending-message');

  async function loadPending() {
    if (!token) return;
    try {
      const response = await fetch('/api/management/pending-operations', {cache:'no-store', redirect:'manual'});
      if (!response.ok) throw new Error('操作账本暂不可读');
      const data = await response.json();
      pending.hidden = data.operations.length === 0 && !pendingMessage.textContent;
      pendingRows.replaceChildren();
      for (const row of data.operations) {
        const item = document.createElement('li');
        const text = document.createElement('span');
        const label = row.kind === 'tuning' ? '分组 #'+row.group_id+' 自动调参' :
          row.kind === 'rest' ? '定时停调' : row.kind === 'schedule' ? '接单开关待核对' : '人工调整待核对';
        const resting = row.phase === 'resting' && Number.isFinite(row.until);
        const overdue = resting && row.until * 1000 <= Date.now();
        text.textContent = '账号 #'+row.account_id+' · '+label+
          (overdue ? ' · 已到恢复时间，等待回组，请核对恢复状态。' : resting ? ' · 正常静置，预计恢复 '+time(new Date(row.until*1000).toISOString())+'。无需结案。' : ' · 待核对 ');
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = '账号已删除，核验结案';
        button.onclick = async () => {
          if (!confirm('仅在主站确认账号已删除时结案。继续核对账号 #'+row.account_id+'？')) return;
          button.disabled = true;
          try {
            const payload = {account_id:Number(row.account_id), operation_id:row.operation_id};
            if (row.kind === 'tuning') payload.tuning_group = row.tuning_group;
            const response = await fetch('/api/management/close-missing-account', {method:'POST', redirect:'manual',
              headers:{'Content-Type':'application/json', 'X-Ops-Token':token},
              body:JSON.stringify(payload)});
            const result = await response.json();
            if (!response.ok || result.outcome !== 'closed') throw new Error(result.error || '未能结案');
            pendingMessage.textContent = '主站已确认账号不存在，操作已结案。';
            await Promise.all([loadPending(), load()]);
          } catch (error) {
            pendingMessage.textContent = error.message || '结案结果未确认，请刷新核对。';
          } finally {
            button.disabled = false;
          }
        };
        const open = document.createElement('a');
        open.href = '/accounts?account='+encodeURIComponent(row.account_id);
        open.textContent = '打开账号处理';
        item.append(text, button, open);
        pendingRows.append(item);
      }
    } catch (error) {
      pending.hidden = false;
      pendingMessage.textContent = error.message;
    }
  }

  async function load() {
    try {
      const response = await fetch('/api/management/overview', {cache: 'no-store', redirect: 'manual'});
      if ([401, 403].includes(response.status) || response.type === 'opaqueredirect') {
        throw new Error('管理权限已失效，请重新登录');
      }
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || '分组状态暂不可读');
      rows.replaceChildren();
      for (const group of data.groups) {
        const row = rows.insertRow();
        const link = document.createElement('a');
        link.href = group.id === null ? '/accounts' : '/?group_id=' + encodeURIComponent(group.id);
        link.textContent = group.id === null ? group.name + ' · 账号列表' : group.name + ' · #' + group.id + ' · 请求日志';
        row.insertCell().append(link);
        for (const field of ['total', 'healthy', 'disabled', 'unavailable', 'unknown']) {
          row.insertCell().textContent = group[field] ?? '0';
        }
      }
      status.textContent = [
        data.stale ? '账号快照待更新' : '',
        data.accounts + ' 个账号',
        '账号快照 ' + time(data.account_snapshot),
        '运维同步 ' + time(data.last_sync),
        '逾期回组 ' + (data.overdue ?? '—'),
        '调参待核对 ' + (data.unconfirmed ?? '—'),
        '调度待核对 ' + (data.pending_schedule ?? '—'),
        '用卡待核对 ' + (data.pending_cards ?? '—'),
        data.pending_cards > 0 ? '请先核对主站用卡记录，账号不在列表时仍保留待核对记录，请勿重复用卡' : '',
      ].filter(Boolean).join(' · ');
      table.hidden = data.groups.length === 0;
    } catch (error) {
      status.textContent = error.message || '分组状态暂不可读';
    }
  }
  load();
  loadPending();
})();
