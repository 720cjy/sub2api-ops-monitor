const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
test('normal resting records remain verifiable and show their deadline',async()=>{
 const values=new Map();
 const make=()=>({textContent:'',hidden:false,children:[],append(...items){this.children.push(...items)},replaceChildren(){this.children=[]}});
 const get=id=>{if(!values.has(id))values.set(id,make());return values.get(id)};
 const record={account_id:'1',kind:'tuning',phase:'resting',until:2000000000,group_id:19,tuning_group:null,operation_id:'a'.repeat(32)};
 const urls=[];
 vm.runInNewContext(fs.readFileSync(__dirname+'/manage.js','utf8'),{
  Intl,Date,Number,document:{getElementById:get,querySelector:()=>({content:'synthetic'}),createElement:make},
  setInterval(){},fetch:async url=>{urls.push(url);return {ok:true,json:async()=>url.includes('pending-operations')?{operations:[record]}:{groups:[]}}}
 });
 await new Promise(setImmediate);
 const item=get('pending-rows').children[0];
 assert.match(item.children[0].textContent,/正常静置/);
 assert.match(item.children[0].textContent,/预计恢复/);
 assert.match(item.children[1].textContent,/核验结案/);
 assert.ok(urls.every(url=>!url.includes('close-missing')));
});

test('overdue and manual rest records show their actual state',async()=>{
 const values=new Map();
 const make=()=>({textContent:'',hidden:false,children:[],append(...items){this.children.push(...items)},replaceChildren(){this.children=[]}});
 const get=id=>{if(!values.has(id))values.set(id,make());return values.get(id)};
 const records=[{account_id:'1',kind:'tuning',phase:'resting',until:1,group_id:19},
                {account_id:'2',kind:'rest',phase:'resting',until:3000000000}];
 vm.runInNewContext(fs.readFileSync(__dirname+'/manage.js','utf8'),{
  Intl,Date,Number,document:{getElementById:get,querySelector:()=>({content:'synthetic'}),createElement:make},
  setInterval(){},fetch:async url=>({ok:true,json:async()=>url.includes('pending-operations')?{operations:records}:{groups:[]}})
 });
 await new Promise(setImmediate);
 const list=get('pending-rows').children.map(item=>item.children[0].textContent);
 assert.match(list[0],/已到恢复时间/);
 assert.doesNotMatch(list[0],/正常静置/);
 assert.match(list[1],/正常静置/);
 assert.match(list[1],/预计恢复/);
});
