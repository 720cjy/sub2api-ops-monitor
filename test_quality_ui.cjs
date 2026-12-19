const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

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
    id:String(i), name:'user-'+i, action:i<20?'维持':'继续采样', windows:[],daily:{},load:[],
    groups:[{id:'1',name:'<b>test</b>',conditions:[],windows:[]}]
  }));
  const speeds = rows.map((r,i)=>({account_id:r.id,group_id:'1', model:i<25?'a':'b',recent_metrics:{},reasons:[]}));
  const data = {review:{rows},rows:[...speeds,...speeds],coverage_hours:24};
  let load, expire, timeout, stall=false, failed=false;
  const calls=[];
  const document = {
    querySelector:()=>tabs, createElement:element, head:{appendChild(){}},
    addEventListener(name,handler){expire=handler;},
  };
  vm.runInNewContext(readFileSync(join(__dirname,'quality.js'),'utf8'), {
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
  assert.match(get('#quality-rows').innerHTML,/&lt;b&gt;test/);
  get('#quality-rows').click({target:{dataset:{account:'0'}}});
  assert.match(get('#quality-rows').innerHTML,/两个完整窗口/);
  assert.match(get('#quality-rows').innerHTML,/速度依据 · 最近 24 小时/);
  assert.doesNotMatch(get('#quality-rows').innerHTML,/72 小时|7 天内/);
  data.coverage_hours=null;
  await load();
  assert.match(get('#quality-rows').innerHTML,/用量尚未完整同步/);
  data.coverage_hours=168;
  await load();
  assert.match(get('#quality-rows').innerHTML,/最近 72 小时/);
  assert.match(get('#quality-rows').innerHTML,/7 天内/);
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
  data.review.rows = rows.slice(0,20);
  await load();
  assert.match(info(),/1 \/ 1 .*20 条/);
  get('#quality-state').value='继续采样';
  get('#quality-state').change();
  assert.match(get('#quality-rows').innerHTML,/没有符合/);
  failed=true;
  await load();
  assert.equal(count(),0);
  assert.match(get('#quality-message').textContent,/已隐藏/);
  failed=false;
  await load();
  assert.equal(count(),20);
  assert.ok(calls.every(([url,method])=>url==='/api/quality?view=accounts' && method==='GET'));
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
  expire();
  assert.equal(count(),0);
  assert.equal(info(),'');
  assert.equal(get('#quality-page').disabled,true);
});
