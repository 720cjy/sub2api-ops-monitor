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
