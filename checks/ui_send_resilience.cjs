// 回归：发送卡住时不能拖垮网页
//   1) api() 必须自带超时（AbortController），否则卡住的请求会占满浏览器连接池，
//      导致整页连刷新都发不出去（"发消息卡住 → 网页刷新不了"）。
//   2) 发送进行中暂停 0.3s 轮询，避免刷新请求和发送抢连接。
//   3) 发送结果未知（超时）时必须结束"发送中"状态并刷新对账，不能一直显示发送中。
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const html=fs.readFileSync('checks/console_fixture.html','utf8');
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\(async function init\(\)\{ checkAuth\(\); \}\)\(\);\s*$/,'');
const {document}=require('linkedom').parseHTML(html);

let fetchCalls=0, aborted=0;
const H={
  console,Math,JSON,Date,Promise,ArrayBuffer,String,Object,Number,Error,RegExp,Set,Map,
  encodeURIComponent,decodeURIComponent,parseInt,isNaN,performance,
  AbortController:class{constructor(){this.signal={aborted:false};}
    abort(){this.signal.aborted=true;aborted++;}},
  localStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}},
  sessionStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}},
  alert:()=>{},confirm:()=>true,
  setInterval:()=>1,clearInterval:()=>{},clearTimeout:(id)=>{clearTimeoutIds.push(id);},
  setTimeout:(f,ms)=>{timers.push({f,ms});return timers.length;},
  location:{reload:()=>{}},FileReader:class{},document,Event:class{},
  // 永远不返回的 fetch，模拟"卡住"
  fetch:(url,opt)=>{
    fetchCalls++;
    return new Promise((resolve,reject)=>{
      if(opt&&opt.signal){
        opt.signal.__reject=reject;
      }
    });
  },
  window:null,self:null,globalThis:null,
};
const timers=[],clearTimeoutIds=[];
H.window=H;H.self=H;H.globalThis=H;
const ctx=vm.createContext(H);
vm.runInContext(script,ctx,{timeout:3000});
const run=s=>vm.runInContext(s,ctx),get=s=>run(s);

(async()=>{
  // ---- 1) api() 卡住时必须超时返回，而不是永久挂住 ----
  run(`sid='TESTSID';`);
  const p1=run(`api('/api/messages?limit=1')`);
  // 允许微任务推进
  await new Promise(r=>setImmediate(r));
  assert(fetchCalls>=1,'api() 应该发起 fetch');
  // 触发 timeout（测试里 setTimeout 是收集器，手动执行到期的定时器）
  assert(timers.length>0,'api() 必须注册超时定时器（否则无超时）');
  const t=timers[0];
  assert(typeof t.ms==='number' && t.ms>0,'超时时间必须为正数，实际 '+t.ms);
  t.f();
  const res=await p1;
  assert(res && res.ok===false,'超时后必须返回失败结果，实际 '+JSON.stringify(res));
  assert(res.timed_out===true,'超时结果必须带 timed_out 标记，实际 '+JSON.stringify(res));
  assert(aborted>=1,'超时必须 abort 请求，释放浏览器连接');
  console.log('PASS api() 自带超时并 abort，卡住的请求不会占死连接');

  // ---- 2) 发送类接口超时更长，但仍有限 ----
  timers.length=0;
  const p2=run(`api('/api/send',{method:'POST',body:'{}'})`);
  await new Promise(r=>setImmediate(r));
  assert(timers.length>0,'发送接口也要有超时');
  const ms2=timers[0].ms;
  assert(ms2>=20000 && ms2<=120000,'发送超时应放宽但仍有限，实际 '+ms2);
  timers[0].f();
  const r2=await p2;
  assert(r2.timed_out===true,'发送超时同样要标记 timed_out');
  console.log('PASS 发送接口超时 '+ms2+'ms（有限但比普通请求宽松）');

  // ---- 3) 轮询在 sending 时必须让路（pollTick 是轮询体的可测入口） ----
  assert(typeof get('pollTick')==='function','轮询体必须抽成 pollTick 以便复用/测试');
  run(`sending=false; window.__polls=0;
       load=async function(){window.__polls++;};
       loadGroups=async function(){}; syncMuteStatus=async function(){};`);
  run('sending=true; window.__pollRet=pollTick();');
  assert.equal(get('window.__polls'),0,'sending=true 时轮询不应触发 load');
  assert.equal(get('window.__pollRet'),false,'sending=true 时 pollTick 应返回 false');
  run('sending=false; window.__pollRet2=pollTick();');
  assert(get('window.__polls')>0,'sending=false 时轮询应恢复');
  assert.equal(get('window.__pollRet2'),true,'sending=false 时 pollTick 应返回 true');
  console.log('PASS 发送进行中暂停 0.3s 轮询，结束后自动恢复');

  // ---- 4) 发送结果未知时必须退出"发送中"并刷新对账 ----
  run(`currentGroup='101'; currentGroupOpenid='OPENID_A'; sending=false; atList=[]; pendingImages=[];
       document.getElementById('sendText').value='卡住的消息'; lastInputValue='卡住的消息';
       window.__loads=0; load=async function(){window.__loads++;};
       api=async function(url,opt){ if(url.indexOf('/api/send')===0) return {ok:false,error:'请求超时',timed_out:true}; return {ok:true}; };`);
  timers.length=0;
  run('doSend()');
  // doSend 是异步的：推进微任务
  for(let i=0;i<12;i++) await new Promise(r=>setImmediate(r));
  const st=get('sending');
  assert.equal(st,false,'结果未知后必须结束发送中状态（按钮可再点）');
  const btn=run(`document.querySelector('.sendbar .btn-green').textContent`);
  assert(!/发送中/.test(btn),'按钮不能停留在"发送中..."，实际 '+btn);
  const msgTxt=run(`document.getElementById('sendMsg').textContent`);
  assert(/未知|核对/.test(msgTxt),'必须提示结果未知/正在核对，实际 '+msgTxt);
  assert(get('window.__loads')>0,'结果未知后必须刷新对账，让已发出的消息显示出来');
  console.log('PASS 结果未知时退出发送中、提示核对并刷新，不再长期显示"发送中"');

  console.log('UI SEND RESILIENCE CHECKS PASSED');
})().catch(e=>{process.stderr.write(String(e&&e.stack||e)+'\n');process.exitCode=1;});
