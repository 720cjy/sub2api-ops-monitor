'use strict';

// Both views must remember the original nonce until an ambiguous POST is accounted for.
const scheduleClient = (() => {
  const key = 'ops-schedule-pending-v1';
  function load() {
    const entries = new Map();
    try {
      for (const [id, request] of JSON.parse(sessionStorage.getItem(key) || '[]')) {
        if (Number.isSafeInteger(id) && id > 0 && typeof request === 'string' && /^[0-9a-f]{32}$/.test(request))
          entries.set(id, {request});
      }
    } catch { /* Server intents still protect the account if browser storage is unavailable. */ }
    return entries;
  }
  function save(entries) {
    try {
      const pairs = Array.from(entries, ([id, entry]) => [id, entry.request]).filter(([, request]) => request);
      sessionStorage.setItem(key, JSON.stringify(pairs));
    } catch { /* Keep the in-memory record until this page closes. */ }
  }
  function change(id, expected) {
    if (typeof expected !== 'boolean' || !Number.isSafeInteger(id) || id < 1) return null;
    const nonce = crypto.getRandomValues(new Uint8Array(16));
    return {schedulable:!expected, expected, operation_id:Array.from(nonce, b=>b.toString(16).padStart(2,'0')).join('')};
  }
  function send(id, body, request) {
    if (!Number.isSafeInteger(id) || id < 1) throw Error('无效账号 ID');
    let path = '/api/accounts/'+id+'/schedulable';
    if (!body && request) path += '?operation_id='+encodeURIComponent(request);
    const options = {method:body ? 'POST' : 'GET', cache:'no-store', redirect:'manual', signal:AbortSignal.timeout(45000),
      headers:{'X-Ops-Token':document.querySelector('meta[name="ops-write-token"]').content}};
    if (body) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
    return fetch(path, options);
  }
  function verified(id, response, result) {
    return result.id === id && typeof result.schedulable === 'boolean' &&
      ((response.ok && ['confirmed','verified'].includes(result.outcome)) ||
       ['conflict','rejected'].includes(result.outcome));
  }
  function tuningNote(result) {
    if (result.tuning_schedule_hold && result.schedulable === false) return ' · 自动调参已随调度暂停';
    if (result.tuning_hold) return ' · 自动调参已暂挂，可在账号页核对';
    if (result.tuning_resumed) return ' · 已解除自动调参暂挂';
    return '';
  }
  return {load, save, change, send, verified, tuningNote};
})();
