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
    querySelector: get, dataset:{}, value:'', scrollIntoView(){},
    replaceChildren(){this.innerHTML='';},
  });
  function get(id) {return elements[id] ||= element();}
  const tabs = {appendChild(){}, parentElement:{appendChild(){}}};
  const rows = Array.from({length:41}, (_,i)=>({
    account_name:'user-'+i, model:i<25?'a':'b', metrics:{}, reasons:[], state:i<20?'正常':'待观察'
  }));
  const data = {rows,states:{},coverage:{},client_requests:{},absolute_tps_floors:[]};
  let load, expire;
  const document = {
    querySelector:()=>tabs, createElement:element, head:{appendChild(){}},
    addEventListener(name,handler){expire=handler;},
  };
  vm.runInNewContext(readFileSync(join(__dirname,'quality.js'),'utf8'), {
    document, setInterval(fn){load=fn;}, Option:function(){},
    fetch:async()=>({ok:true,json:async()=>data}),
  });
  const count = () => (get('#quality-rows').innerHTML.match(/<tr>/g)||[]).length;
  const info = () => get('#quality-info').textContent;
  await load();
  assert.equal(count(),20);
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
  get('#quality-state').value='待观察';
  get('#quality-state').change();
  assert.match(get('#quality-rows').innerHTML,/没有符合/);
  expire();
  assert.equal(count(),0);
  assert.equal(info(),'');
  assert.equal(get('#quality-page').disabled,true);
});
