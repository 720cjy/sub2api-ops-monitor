const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const script = ['schedule.js', 'quality.js'].map(file => readFileSync(join(__dirname, file), 'utf8')).join('\n');

test('quality pages contain 20 filtered rows, keep position on refresh and clear on expiry', async () => {
  const elements = {};
  const element = () => ({
    classList:{add(){}, remove(){}, contains(){return false;}},
    addEventListener(key, fn){this[key] = fn;},
    querySelector: get, querySelectorAll(){return [];},dataset:{}, value:'', scrollIntoView(){},
    replaceChildren(){this.innerHTML='';},
  });
  function get(id) {return elements[id] ||= element();}
  const tabs = {appendChild(){}, parentElement:{appendChild(){}}};
  const rows = Array.from({length:41}, (_,i)=>({
    id:String(i), name:'user-'+i, groups:[{id:'1',name:'<b>test</b>'}],
    valid:1, average_tps:i<20?10:40, slow:i<20?1:0, average_first_ms:300,
    samples:[{at:1730000000,model:i<25?'a':'b',output:10,duration_ms:1000,first_ms:300,tps:i<20?10:40}],
  }));
  const data = {rows,complete:true,retention_hours:168,updated_at:1730000000};
  let load, expire, timeout, stall=false, failed=false;
  const calls=[];
  const document = {
    querySelector:()=>tabs, createElement:element, head:{appendChild(){}},
    addEventListener(name,handler){expire=handler;},
  };
  vm.runInNewContext(script, {
    document, AbortController, setInterval(fn){load=fn;}, Option:function(){},
    setTimeout(fn){timeout=fn;},clearTimeout(){},
    fetch:async(url,options)=>{
      calls.push([url,options.method||'GET']);
      if (stall) return new Promise((_,reject)=>options.signal.addEventListener('abort',()=>reject(Error())));
      return {ok:!failed,json:async()=>data};
    },
  });
  const count = () => (get('#quality-rows').innerHTML.match(/<tr>/g)||[]).length;
  const info = () => get('#quality-info').textContent;
  await load();
  assert.equal(count(),20);
  assert.match(get('#quality-message').textContent,/20 tok\/s 仅供看板参考.*128 个 token.*3 条低于 15 tok\/s/);
  assert.match(get('#quality-rows').innerHTML,/&lt;b&gt;test/);
  get('#quality-rows').click({target:{dataset:{account:'0'}}});
  assert.match(get('#quality-rows').innerHTML,/最新在前/);
  assert.match(get('#quality-rows').innerHTML, /首字 300 ms.*10.00 tok.s/);
  get('#quality-sort').value='fast';
  get('#quality-sort').change();
  assert.match(get('#quality-rows').innerHTML, /^<tr><td><b>user-20</);
  get('#quality-sort').value='recent';
  get('#quality-sort').change();
  get('#quality-search').value='user-40';
  get('#quality-search').input();
  assert.equal(count(),1);
  get('#quality-search').value='';
  get('#quality-search').input();
  assert.equal(get('#quality-prev').disabled,true);
  get('#quality-next').onclick();
  await load();
  assert.equal(count(),20);
  assert.match(info(),/2 \/ 3/);
  get('#quality-page').value='100';
  get('#quality-page').onkeydown({key:'Enter'});
  assert.equal(count(),1);
  assert.match(get('#quality-rows').innerHTML,/user-40/);
  assert.equal(get('#quality-next').disabled,true);
  get('#quality-model').value='a';
  get('#quality-model').change();
  assert.match(info(),/1 \/ 2 .*25 条/);
  get('#quality-next').onclick();
  assert.equal(count(),5);
  data.rows = rows.slice(0,20);
  await load();
  assert.match(info(),/1 \/ 1 .*20 条/);
  get('#quality-state').value='normal';
  get('#quality-state').change();
  assert.match(get('#quality-rows').innerHTML,/没有符合/);
  failed=true;
  await load();
  assert.equal(count(),0);
  assert.match(get('#quality-message').textContent,/已隐藏/);
  failed=false;
  await load();
  assert.equal(count(),20);
  assert.ok(calls.every(([url,method])=>url==='/api/quality?view=recent-tps' && method==='GET'));
  stall=true;
  const pending=load(), n=calls.length;
  await load();
  assert.equal(calls.length,n);
  timeout();
  await pending;
  assert.equal(count(),0);
  assert.match(get('#quality-message').textContent,/超时/);
  stall=false;
  await load();
  assert.equal(count(),20);
  data.rows = [{...rows[1],name:'<img src=x>',average_tps:null,valid:0,samples:[]},
    {...rows[2],average_tps:19.999,samples:[{...rows[2].samples[0],model:'<script>'}]}];
  data.complete=false;
  await load();
  assert.match(get('#quality-note').textContent,/尚未完整/);
  const body=get('#quality-rows').innerHTML;
  assert.match(body,/&lt;img src=x&gt;/);
  assert.match(body,/&lt;script&gt;/);
  assert.doesNotMatch(body,/<img|<script/);
  assert.match(body,/暂无请求/);
  assert.match(body,/&lt;20/);
  expire();
  assert.equal(count(),0);
  assert.equal(info(),'');
  assert.equal(get('#quality-page').disabled,true);
});

function scheduleView(options = {}) {
  const elements = new Map();
  function get(id) {
    if (!elements.has(id)) elements.set(id, {
      value:'', dataset:{}, classList:{contains:()=>false}, querySelector:get,
      replaceChildren(){this.innerHTML='';}, addEventListener(name, fn){this[name]=fn;},
    });
    return elements.get(id);
  }
  const tabs = {appendChild(){},parentElement:{appendChild(){}}};
  const calls = [], prompts = [], storage = options.storage || new Map();
  const row = {id:'21',name:'A <B>',priority:0,schedulable:true,groups:[],samples:[],valid:0,...options.row};
  const view = {rows:[row],scheduling_enabled:options.enabled ?? true, scheduling_readonly_reason:'服务端只读'};
  let load, expire;
  vm.runInNewContext(script, {
    scopedTuningURL:options.scopedTuningURL,
    multipleTuningGroups:options.multipleTuningGroups,
    document:{
      querySelector:selector=>selector==='.tabs'?tabs:{content:'test-token'}, createElement:get, head:{appendChild(){}},
      addEventListener(name, fn){expire=fn;},
    },
    crypto:require('node:crypto').webcrypto, AbortController, AbortSignal,
    sessionStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)},
    setInterval(fn){load=fn;},setTimeout(){},clearTimeout(){},
    confirm(message){prompts.push(message);return !options.cancel;},
    fetch:async(url,init)=>{
      if (url.startsWith('/api/quality?view=recent-tps')) return options.poll ? options.poll() : Response.json(view);
      calls.push([url,init]);
      return options.action(url,init);
    },
  });
  const rows=get('#quality-rows');
  return {load, expire, calls, prompts, view, html:()=>rows.innerHTML,
    adjust:value=>rows.change({target:{dataset:{priority:row.id},value:String(value)}}),
    click:(check='')=>rows.click({target:{dataset:{schedule:row.id,check}}})};
}

test('TPS review links preserve tuning group and site scheduling does not override group holds', async () => {
  const ui=scheduleView({row:{priority:1,priority_ref:'a'.repeat(24)},
    scopedTuningURL:path => path+(path.includes('?')?'&':'?')+'tuning_group=20',
    multipleTuningGroups:()=>true,
    action:url=>url.endsWith('/schedulable')
      ? Response.json({id:21,schedulable:false,outcome:'confirmed',tuning_hold:true})
      : Response.json({outcome:'pending'},{status:502})});
  await ui.load();
  await ui.adjust(2);
  assert.equal(ui.calls[0][0],'/api/accounts/21/priority?tuning_group=20');
  assert.match(ui.html(), /href="\/accounts\?tuning_group=20"/);
  await ui.load();
  await ui.click();
  assert.equal(ui.calls[1][0],'/api/accounts/21/schedulable');
  assert.doesNotMatch(ui.html(),/自动调参已暂挂/);
});

test('TPS schedule displays zero and forbids unsafe ids or read-only writes', async () => {
  for (const options of [{enabled:false},{row:{id:'9007199254740993'}},{row:{schedulable:null}}]) {
    const ui=scheduleView(options);
    await ui.load();
    assert.match(ui.html(), /class="q-priority">0</);
    assert.doesNotMatch(ui.html(), /A <B>/);
    if (options.enabled===false) assert.match(ui.html(), /title="服务端只读" disabled/);
    if (options.row?.schedulable===null) assert.match(ui.html(), /核对调度/);
    await ui.click();
    assert.equal(ui.prompts.length,0);
    assert.equal(ui.calls.length,0);
  }
});

test('TPS schedule uses the original flag and token once, ignoring a late poll and duplicate clicks', async () => {
  let reply, finishPoll;
  const options={action:()=>new Promise(resolve=>{reply=resolve;})};
  const ui=scheduleView(options);
  await ui.load();
  options.poll=()=>new Promise(resolve=>{finishPoll=resolve;});
  const previous=ui.load();
  const writing=ui.click();
  await ui.click();
  await ui.load();
  assert.equal(ui.calls.length,1);
  assert.equal(ui.prompts.length,0);
  assert.match(ui.html(),/核对中/);
  const [path, init]=ui.calls[0], body=JSON.parse(init.body);
  assert.equal(path,'/api/accounts/21/schedulable');
  assert.equal(init.method,'POST');
  assert.equal(init.headers['X-Ops-Token'],'test-token');
  assert.match(body.operation_id,/^[0-9a-f]{32}$/);
  assert.deepEqual(body,{expected:true,schedulable:false,operation_id:body.operation_id});
  reply(Response.json({id:21,schedulable:false,outcome:'confirmed',tuning_hold:true}));
  await writing;
  finishPoll(Response.json(ui.view));
  await previous;
  assert.match(ui.html(), /aria-checked="false"/);
  assert.match(ui.html(), /自动调参已暂挂/);
});

test('TPS row shows that a verified enable cleared its scheduling hold', async () => {
  const ui=scheduleView({row:{schedulable:false}, action:()=>Response.json(
    {id:21,schedulable:true,outcome:'confirmed',tuning_hold:false,tuning_resumed:true})});
  await ui.load();
  await ui.click();
  assert.match(ui.html(), /已解除自动调参暂挂/);
  assert.equal(ui.calls.length,1);
  assert.equal(ui.prompts.length,0);
});

test('priority selects submit one bound change and display only the verified level', async () => {
  let reply;
  const row={priority:1,priority_ref:'a'.repeat(24)};
  const ui=scheduleView({row, action:()=>new Promise(resolve=>{reply=resolve;})});
  await ui.load();
  assert.match(ui.html(), /data-priority="21"/);
  assert.match(ui.html(), /value="1" selected/);
  for (const n of [0,1,2.5,5]) await ui.adjust(n);
  assert.equal(ui.calls.length,0);
  const change=ui.adjust(4);
  await ui.adjust(2);
  await ui.click();
  assert.equal(ui.calls.length,1);
  const [url,init]=ui.calls[0];
  assert.equal(url,'/api/accounts/21/priority');
  assert.equal(init.method,'POST');
  assert.equal(init.headers['X-Ops-Token'],'test-token');
  assert.deepEqual(JSON.parse(init.body),{expected:1,priority:4,priority_ref:row.priority_ref});
  assert.match(ui.html(),/核对中/);
  assert.doesNotMatch(ui.html(),/value="4" selected/);
  reply(Response.json({id:21,outcome:'confirmed',priority:4,priority_ref:'b'.repeat(24)}));
  await change;
  assert.match(ui.html(),/value="4" selected/);
  assert.match(ui.html(),/优先级已确认 1 → 4/);
  assert.equal(ui.prompts.length,0);
});

test('priority stays read-only without scope and after an ambiguous or stale write', async () => {
  const row={priority:2,priority_ref:'a'.repeat(24)};
  for (const opt of [{enabled:false,row},{row:{...row,priority_ref:null}},{row:{...row,schedulable:false}},
      {row:{...row,priority_pending:true}},{row:{...row,id:'9007199254740992'}}]) {
    const ui=scheduleView(opt);
    await ui.load();
    assert.doesNotMatch(ui.html(), /data-priority=/);
    await ui.adjust(3);
    assert.equal(ui.calls.length,0);
  }
  for (const action of [()=>{throw Error('offline');},()=>Response.json({id:22,priority:3,outcome:'confirmed'}),
    ()=>Response.json({id:21,priority:1,outcome:'conflict',error:'已变化 <tag>'},{status:409})]) {
    const ui=scheduleView({row,action});
    await ui.load();
    await ui.adjust(3);
    await ui.adjust(3);
    assert.equal(ui.calls.length,1);
    assert.doesNotMatch(ui.html(),/data-priority=|<tag>|优先级已确认/);
    assert.match(ui.html(),/待核对|已变化 &lt;tag&gt;/);
  }
});

test('an interrupted switch survives reload, checks by nonce and never resends the change', async () => {
  const storage=new Map();
  const failed=scheduleView({storage,action:()=>{throw Error('offline');}});
  await failed.load();
  await failed.click();
  assert.match(failed.html(),/核对调度/);
  const nonce=JSON.parse(failed.calls[0][1].body).operation_id;
  const retry=scheduleView({storage,action:()=>Response.json({id:21,schedulable:false,outcome:'verified'})});
  await retry.load();
  await retry.click();
  assert.equal(retry.calls.length,0);
  await retry.click('read');
  assert.equal(retry.calls.length,1);
  assert.equal(retry.calls[0][0],'/api/accounts/21/schedulable?operation_id='+nonce);
  assert.equal(retry.calls[0][1].method,'GET');
  assert.equal(retry.calls[0][1].headers['X-Ops-Token'],'test-token');
  assert.match(retry.html(),/aria-checked="false"/);
  assert.equal(storage.get('ops-schedule-pending-v1'),'[]');
});

test('TPS conflicts reflect the server state and an expired session discards late replies', async () => {
  let reply;
  const options={action:()=>Response.json({id:21,schedulable:false,outcome:'conflict',error:'状态已变化 <tag>'},{status:409})};
  const ui=scheduleView(options);
  await ui.load();
  await ui.click();
  assert.match(ui.html(), /aria-checked="false"/);
  assert.match(ui.html(), /状态已变化 &lt;tag&gt;/);
  options.action=()=>new Promise(resolve=>{reply=resolve;});
  const change=ui.click();
  ui.expire();
  reply(Response.json({id:21,schedulable:true,outcome:'confirmed'}));
  await change;
  assert.equal(ui.html(),'');
});

test('TPS schedule fails closed when operator authorization changes', async () => {
  for (const response of [
    Response.json({outcome:'not_sent',error:'当前操作员无调度写入权限'},{status:403}),
    Response.json({error:'登录失效'},{status:403}),
    new Response('<html>login</html>',{status:403}),
  ]) {
    const storage = new Map();
    const ui=scheduleView({storage,action:()=>response});
    await ui.load();
    await ui.click();
    await ui.click();
    assert.equal(ui.calls.length,1);
    assert.equal(storage.get('ops-schedule-pending-v1'), '[]');
    if (ui.html()) assert.match(ui.html(), /disabled/);
  }
});

test('TPS drops private request IDs on sign-out or loss of visibility but keeps them on outages', async () => {
  const key = 'ops-schedule-pending-v1';
  for (const change of ['expired','readonly','removed']) {
    const storage = new Map();
    const options = {storage, action:()=>{throw Error('offline');}};
    const ui = scheduleView(options);
    await ui.load();
    await ui.click();
    const nonce = JSON.parse(ui.calls[0][1].body).operation_id;
    options.poll=()=>Response.json({error:'同步失败'},{status:503});
    await ui.load();
    assert.deepEqual(JSON.parse(storage.get(key)), [[21,nonce]]);
    options.poll=()=>Response.json({...ui.view,scheduling_enabled:false,scheduling_unavailable:true});
    await ui.load();
    assert.deepEqual(JSON.parse(storage.get(key)), [[21,nonce]]);
    if (change==='expired') ui.expire();
    else {
      options.poll=()=>Response.json(change==='readonly' ? {...ui.view,scheduling_enabled:false} : {...ui.view,rows:[]});
      await ui.load();
    }
    assert.equal(storage.get(key),'[]');
    assert.doesNotMatch(ui.html(),/核对调度/);
  }
});
