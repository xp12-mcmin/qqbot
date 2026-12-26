// 回归：网页端不能"突然收不到后端信息、再也不刷新"
// 关键场景（此前真实出现过，且已复现为活锁）：
//   轮询每 300ms 调一次 pollTick → load()，而 load() 每次开头都 ++lastRenderSeq。
//   当后端响应慢于轮询间隔（例如 500ms）时，每个响应返回时 lastRenderSeq 已被
//   更新的请求推进 → `renderSeq!==lastRenderSeq` 恒成立 → 所有响应被丢弃 →
//   页面永远不刷新。修复：轮询加"在途锁"，同一时刻只有一轮在途。
// 另验证：sending 标志卡死超过 120s 时强制恢复刷新，避免永久停摆。
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const html=fs.readFileSync('checks/console_fixture.html','utf8');
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\(async function init\(\)\{ checkAuth\(\); \}\)\(\);\s*$/,'');
const {document}=require('linkedom').parseHTML(html);

function buildHost(nowRef){
  const H={console,Math,JSON,Date,Promise,String,Object,Number,Error,RegExp,Set,Map,
    encodeURIComponent,decodeURIComponent,parseInt,isNaN,performance,URL,
    AbortController:class{constructor(){this.signal={}}abort(){}},
    localStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}},
    sessionStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}},
    alert:()=>{},confirm:()=>true,setInterval:()=>1,clearInterval:()=>{},clearTimeout:()=>{},
    setTimeout:()=>0,
    location:{reload:()=>{}},FileReader:class{},Event:class{},
    fetch:async()=>({json:async()=>({ok:true})}),
    document,window:null,self:null,globalThis:null};
  H.window=H;H.self=H;H.globalThis=H;
  return H;
}

// 用可控时钟替换 Date.now，便于测试 sending 超时兜底
let fakeNow=1000000;
const realDateNow=Date.now;
Date.now=()=>fakeNow;

const H=buildHost();
const ctx=vm.createContext(H);
vm.runInContext(script,ctx,{timeout:3000});
const run=s=>vm.runInContext(s,ctx);

const msgPayload=JSON.stringify([{msg_id:'M1',group_id:'101',group_openid:'OPENID_A',
  nickname:'n',time:'12:00:00',type:'text',text:'后端消息',is_bot:false,recalled:false,
  images:[],local_paths:[],files:[],voices:[],videos:[]}]);

(async()=>{
  // ---------- 1) 慢响应（> 轮询间隔）必须仍能渲染，不能活锁 ----------
  run(`
    currentGroup='101'; currentGroupOpenid='OPENID_A';
    loadGroups=async function(){}; syncMuteStatus=async function(){}; syncChessPanel=async function(){};
    window.__rendered=0; window.__queue=[];
    var _r=renderMsg; renderMsg=function(m){ window.__rendered++; return _r(m); };
    api=function(url){
      return new Promise(function(resolve){
        window.__queue.push(function(){ resolve({ok:true,messages:${msgPayload}}); });
      });
    };
  `);
  const LATENCY=5, POLL=3;      // 500ms 响应 vs 300ms 轮询
  const inFlight=[];
  for(let tick=0; tick<=60; tick++){
    if(tick%POLL===0){
      run('pollTick();');
      await new Promise(r=>setImmediate(r));
      inFlight.push({due:tick+LATENCY});
    }
    for(let i=inFlight.length-1;i>=0;i--){
      if(inFlight[i].due<=tick){
        run('var f=window.__queue.shift(); if(f) f();');
        for(let k=0;k<6;k++) await new Promise(r=>setImmediate(r));
        inFlight.splice(i,1);
      }
    }
  }
  const rendered=run('window.__rendered');
  const issued=run('typeof window.__issued==="number"?window.__issued:0');
  assert(rendered>0, `慢响应被全部丢弃（发起请求若干、渲染 ${rendered} 次）→ 页面永不刷新`);
  assert(/后端消息/.test(run("document.getElementById('msgs').textContent")),'慢响应内容应最终渲染出来');
  console.log(`PASS 后端慢响应（500ms > 300ms 轮询）仍能渲染 ${rendered} 次，不再活锁`);

  // ---------- 2) 同一时刻只允许一轮轮询在途 ----------
  // 先把第 1 步遗留的在途请求全部放行，让 pollInFlight 锁复位
  run('while(window.__queue && window.__queue.length){ window.__queue.shift()(); }');
  for(let k=0;k<8;k++) await new Promise(r=>setImmediate(r));
  assert.equal(run('pollInFlight'),false,'上一轮遗留请求放行后，轮询在途锁应已释放');
  run(`window.__inflight=0; window.__maxInflight=0;
       api=function(){
         // 注意：在途计数必须在这里（同步）递增，不能放进 Promise 执行器以外的回调
         window.__inflight++;
         window.__maxInflight=Math.max(window.__maxInflight,window.__inflight);
         return new Promise(function(resolve){
           window.__queue.push(function(){ window.__inflight--; resolve({ok:true,messages:[]}); });
         });
       };
       window.__queue=[];`);
  for(let t=0;t<8;t++){ run('pollTick();'); await new Promise(r=>setImmediate(r)); }
  const maxInflight=run('window.__maxInflight');
  assert.equal(maxInflight,1,`同一时刻在途轮询应只有 1 个，实际 ${maxInflight}`);
  // 放行请求后锁应释放，可继续轮询
  run('while(window.__queue.length){ window.__queue.shift()(); }');
  for(let k=0;k<6;k++) await new Promise(r=>setImmediate(r));
  run('window.__queue=[];');
  const before2=run('window.__maxInflight');
  run('pollTick();');
  await new Promise(r=>setImmediate(r));
  assert(run('window.__queue.length')>0,'请求完成后应能再次发起轮询（锁已释放）');
  console.log('PASS 轮询在途锁：同一时刻仅 1 个请求，响应不会被更新的请求判为过期');

  // ---------- 3) sending 卡死超时后必须强制恢复刷新 ----------
  // 放行遗留请求，确保轮询在途锁已释放（否则测的是锁而不是 sending 兜底）
  run('while(window.__queue && window.__queue.length){ window.__queue.shift()(); }');
  for(let k=0;k<8;k++) await new Promise(r=>setImmediate(r));
  assert.equal(run('pollInFlight'),false,'测 sending 兜底前应先释放在途锁');
  run('window.__queue=[]; api=function(){ return Promise.resolve({ok:true,messages:[]}); };');
  fakeNow=2000000;
  run('sending=true; sendingSince=Date.now();');
  assert.equal(run('pollTick()'),false,'发送中让路，不应刷新');
  fakeNow=2000000+121000;   // 超过 120s
  const resumed=run('pollTick()');
  assert.equal(resumed,true,'sending 卡死超过 120s 后必须强制恢复刷新');
  assert.equal(run('sending'),false,'强制恢复后 sending 应被复位');
  console.log('PASS sending 卡死 >120s 时强制解除并恢复刷新（避免永久停摆）');

  // ---------- 4) load() 收到 !ok（例如超时）时不能让后续刷新彻底停住 ----------
  run(`window.__queue=[]; window.__calls=0;
       api=function(){ window.__calls++; return Promise.resolve({ok:false,error:'请求超时',timed_out:true}); };`);
  run('pollTick();');
  for(let k=0;k<6;k++) await new Promise(r=>setImmediate(r));
  const callsBefore=run('window.__calls');
  run('pollTick();');
  for(let k=0;k<6;k++) await new Promise(r=>setImmediate(r));
  assert(run('window.__calls')>callsBefore,'请求失败后仍应继续轮询（不能停摆）');
  console.log('PASS 单次请求失败不会让轮询停摆，后续仍继续刷新');

  console.log('UI REFRESH STALL CHECKS PASSED');
})().catch(e=>{process.stderr.write(String(e&&e.stack||e)+'\n');process.exitCode=1;})
 .finally(()=>{ Date.now=realDateNow; });
