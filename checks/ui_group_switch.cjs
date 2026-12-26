// Offline frontend regression for per-group isolation on group switch (Node vm + linkedom).
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const {parseHTML}=require('linkedom');
const html=fs.readFileSync('checks/console_fixture.html','utf8');
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\(async function init\(\)\{ checkAuth\(\); \}\)\(\);\s*$/,'');
const {window:parsed,document}=parseHTML(html);
const sessions={}; const local={wp_sid:'x'};
const input=document.getElementById('sendText');
let sel={start:0,end:0};
Object.defineProperty(input,'selectionStart',{get:()=>Math.min(sel.start,input.value.length),set:v=>{sel.start=v}});
Object.defineProperty(input,'selectionEnd',{get:()=>Math.min(sel.end,input.value.length),set:v=>{sel.end=v}});
input.setSelectionRange=(a,b=a)=>{sel={start:a,end:b}};
input.setRangeText=(s,a,b,mode)=>{const v=input.value;input.value=v.slice(0,a)+s+v.slice(b);sel.start=sel.end=a+s.length;};
input.focus=()=>{};
const events={alerts:[]};
const ctxHosts={console,Math,JSON,Date,Promise,ArrayBuffer,String,Object,Number,Error,RegExp,Set,Map,encodeURIComponent,decodeURIComponent,parseInt,isNaN,performance,URL,
  localStorage:{getItem:k=>local[k]??null,setItem:(k,v)=>local[k]=String(v),removeItem:k=>delete local[k]},
  sessionStorage:{getItem:k=>sessions[k]??null,setItem:(k,v)=>sessions[k]=String(v),removeItem:k=>delete sessions[k]},
  alert:t=>events.alerts.push(String(t)),confirm:()=>true,setInterval:()=>1,clearInterval:()=>{},clearTimeout:()=>{},setTimeout:()=>0,
  location:{reload:()=>{}},FileReader:class{},fetch:async()=>({json:async()=>({ok:true})}),document,window:null,self:null,globalThis:null,
  Event:class{constructor(type){this.type=type}}};
ctxHosts.window=ctxHosts;ctxHosts.self=ctxHosts;ctxHosts.globalThis=ctxHosts;
const ctx=vm.createContext(ctxHosts);
vm.runInContext(script,ctx,{timeout:3000});
const run=s=>vm.runInContext(s,ctx), get=s=>run(s);
const jget=expr=>JSON.parse(run(`JSON.stringify(${expr})`));
run(`checkAuth=async function(){}; loadGroups=async function(){}; startMuteTicker=function(){};`);

function msg(mid,goid,gid,text,extra){
  const now=new Date();
  const nowH=String(now.getHours()).padStart(2,'0');
  const nowM=String(now.getMinutes()).padStart(2,'0');
  const nowS=String(now.getSeconds()).padStart(2,'0');
  return Object.assign({msg_id:mid,group_id:gid,group_openid:goid,nickname:'群友',time:nowH+':'+nowM+':'+nowS,type:'text',text,
    is_bot:false,recalled:false,images:[],local_paths:[],files:[],voices:[],videos:[],forwards:[],mentions:[],mentioned_openids:[]},extra||{});
}
const groupMsgs={
  GO_A:[msg('A_TEXT','GO_A','101','群A消息'),msg('A_FILE','GO_A','101','',{type:'file',files:[{type:'file',name:'A.pdf',filename:'A.pdf',size:2048,url:'',media:'A.pdf'}]})],
  GO_B:[msg('B_TEXT','GO_B','102','群B消息')],
};
const muteAll=[
  {group_openid:'GO_A',member_openid:'M_A',remaining_seconds:100,reason:'',username:''},
  {group_openid:'GO_B',member_openid:'M_B',remaining_seconds:100,reason:'',username:''},
];
const apiCalls=[];
ctxHosts.__hold=null; ctxHosts.__leak=true; ctxHosts.__apiCalls=apiCalls;
ctxHosts.__recallSeq=0; ctxHosts.__recallApplied=false;
ctxHosts.__api=async function(url,opt){
  apiCalls.push(url);
  if(ctxHosts.__hold) await ctxHosts.__hold;
  if(url.indexOf('/api/messages')===0){
    const u=new URL('http://x'+url);
    const goid=u.searchParams.get('group_openid');
    if(goid){
      let arr=(groupMsgs[goid]||[]).slice();
      // 撤回成功后后端已同步缓存，再拉历史时按当前撤回状态返回（幂等）
      if(ctxHosts.__recallApplied && goid==='GO_A'){
        arr=arr.map(function(m){
          if(m.msg_id==='A_TEXT') return Object.assign({},m,{recalled:true,recalled_at:'2026-12-26 15:00:00',recalled_by:'admin-x'});
          return m;
        });
      }
      // simulate a backend leak: GO_B response also includes a GO_A message; frontend must still drop it
      if(ctxHosts.__leak && goid==='GO_B') arr=arr.concat([groupMsgs.GO_A[0]]);
      return {ok:true,messages:JSON.parse(JSON.stringify(arr))};
    }
    return {ok:true,messages:JSON.parse(JSON.stringify(Object.values(groupMsgs).flat()))};
  }
  if(url.indexOf('/api/mute/status')===0){
    const goid=new URL('http://x'+url).searchParams.get('group_openid');
    return {ok:true,mutes:(goid?muteAll.filter(m=>m.group_openid===goid):muteAll).map(x=>Object.assign({},x))};
  }
  if(url.indexOf('/api/groups')===0) return {ok:true,groups:[]};
  if(url.indexOf('/api/recall')===0){
    const body=JSON.parse(opt.body||'{}');
    ctxHosts.__recallCalls=ctxHosts.__recallCalls||[];
    ctxHosts.__recallCalls.push({body, seq:++ctxHosts.__recallSeq});
    if(body.msg_id==='A_TEXT'){ ctxHosts.__recallApplied=true; return {ok:true,recalled:true,recalled_at:'2026-12-26 15:00:00',recalled_by:'admin-x',error:''}; }
    if(body.msg_id==='A_FILE') return {ok:false,recalled:false,error:'HTTP 400 40064004 撤回超时',timed_out:false};
    if(body.msg_id==='A_ALREADY') return {ok:false,recalled:true,error:'HTTP 400 40064010 该消息已被撤回',timed_out:false};
    return {ok:true,recalled:false,error:''};
  }
  return {ok:true};
};
run('api=window.__api;');
ctxHosts.__recallCalls=[]; ctxHosts.__recallSeq=0;
const tick=async(n=3)=>{for(let i=0;i<n;i++) await new Promise(r=>setImmediate(r));};
const box=()=>document.getElementById('msgs');
const txt=()=>box().textContent;

(async()=>{
  // 1) Switch to group A: message area is cleared immediately, history requested by group_openid.
  let release; ctxHosts.__hold=new Promise(r=>release=r);
  run("selectGroup('101','GO_A')");
  assert(txt().includes('正在加载'),'switch must clear message area immediately (loading placeholder)');
  assert(!txt().includes('群A消息')&&!txt().includes('群B消息'),'old/new messages must not linger during loading');
  assert(apiCalls.at(-1).includes('group_openid=GO_A'),'history must be requested by group_openid: '+apiCalls.at(-1));
  release(); ctxHosts.__hold=null;
  await tick();
  assert(txt().includes('群A消息'),'group A text should render after load: '+txt().slice(0,200));
  assert(txt().includes('A.pdf')&&txt().includes('[文件]'),'group A file should render: '+txt().slice(0,200));
  assert(!txt().includes('群B消息'),'group B message must not show in group A');

  // 2) Type draft + pending image for A, then switch to B.
  run("document.getElementById('sendText').value='A的草稿'; saveDraft(); pendingImages=[{id:901,dataUrl:'data:image/png;base64,AA==',filename:'A图.png'}]; renderImgPreviews();");
  run("selectGroup('102','GO_B')");
  assert(txt().includes('正在加载')&&!txt().includes('群A消息')&&!txt().includes('A.pdf'),
    'switching to B must clear A DOM immediately, got: '+txt().slice(0,200));
  assert.equal(input.value,'','B must not see A draft');
  assert.equal(get('pendingImages.length'),0,'B must not see A pending images');
  assert.equal(document.getElementById('imgPreviews').innerHTML,'','B preview DOM must be empty');
  await tick();
  assert(txt().includes('群B消息'),'group B message should render');
  assert(!txt().includes('群A消息')&&!txt().includes('A.pdf'),'leaked A message from API must be filtered out on frontend');
  assert(apiCalls.at(-1).includes('group_openid=GO_B'),'B request must use group_openid');
  assert(!apiCalls.at(-1).includes('group=102'),'must not fall back to numeric group when openid exists');

  // 3) 0.3s style refresh = load() again: still only B (even if API returns leaked A).
  await run('load()');
  assert(txt().includes('群B消息')&&!txt().includes('群A消息')&&!txt().includes('A.pdf'),'refresh must only show current group');

  // 4) Switch back to A: original message/file/draft/pending image are still there.
  run("selectGroup('101','GO_A')");
  await tick();
  assert(txt().includes('群A消息')&&txt().includes('A.pdf'),'switch back to A must restore A messages/files');
  assert(!txt().includes('群B消息'),'B message must not leak into A');
  assert.equal(input.value,'A的草稿','A draft must be restored');
  assert.equal(get('pendingImages.length'),1,'A pending image must be restored');
  assert.equal(get('pendingImages[0].filename'),'A图.png');
  assert(document.getElementById('imgPreviews').innerHTML.includes('A图.png')||document.getElementById('imgPreviews').innerHTML.includes('data:image/png'),'A preview DOM restored');

  // 5) Mute status isolated by group.
  await run('syncMuteStatus()');
  assert.deepEqual(jget('Object.keys(muteInfo)'),['M_A'],'only GO_A mute should be in muteInfo');
  assert(apiCalls.at(-1).includes('group_openid=GO_A'),'mute status must request current group');
  run("selectGroup('102','GO_B')"); await tick();
  await run('syncMuteStatus()');
  assert.deepEqual(jget('Object.keys(muteInfo)'),['M_B'],'only GO_B mute should be in muteInfo');
  run("selectGroup('101','GO_A')"); await tick();

  // 6) File URIs / CQ codes never rendered as plain text.
  const rendered=run(`renderMsg({msg_id:'URI_CHECK',group_id:'101',group_openid:'GO_A',nickname:'云朵',time:'12:00:00',type:'text',text:'看 file:///C:/A/a.pdf 和 [CQ:file,file=file:///C:/A/b.docx] 完',is_bot:true,recalled:false,images:[],local_paths:[],files:[],voices:[],videos:[]})`);
  const {document:rd}=parseHTML('<div>'+rendered+'</div>');
  const bodyText=rd.querySelector('.t')?rd.querySelector('.t').textContent:'';
  assert(!bodyText.includes('file:///'),'file URI must not appear as plain text: '+bodyText);
  assert(bodyText.includes('看')&&bodyText.includes('完'),'normal words around the URI remain: '+bodyText);

  // 7) 撤回机器人/成员自己发的消息：后端 ok 或 40064010 幂等 → 前端立即灰显+标[已撤回]+禁用撤回按钮，
  //    显示 recalled_at/recalled_by 元信息；失败（40064004 超时等）不标已撤回、按钮保持可用。
  run("selectGroup('101','GO_A'); syncMuteStatus()");
  // 让 load() 把 A_TEXT 渲染到 DOM；applyMessageState 已把数据对象挂到 msgEl._msg
  await run('load()');
  await tick();
  let aTextEl=document.querySelector('.msg[data-msgid="A_TEXT"]');
  assert(aTextEl && aTextEl._msg && aTextEl._msg.recalled===false,'A_TEXT must be rendered with _msg ref before recall');
  let recallBtn=aTextEl.querySelector('.recall-btn');
  assert(recallBtn && !recallBtn.disabled,'A_TEXT recall button must be enabled before click, got '+JSON.stringify(recallBtn&&{disabled:recallBtn.disabled}));
  aTextEl._msg.group_id='101'; aTextEl._msg.group_openid='GO_A';
  recallBtn.dataset.gid='101'; recallBtn.dataset.goid='GO_A'; recallBtn.dataset.mid='A_TEXT';
  await run('recall(document.querySelector(".msg[data-msgid=\\"A_TEXT\\"] .recall-btn"))');
  await tick();
  aTextEl=document.querySelector('.msg[data-msgid="A_TEXT"]');
  assert(aTextEl.classList.contains('recalled'),'A_TEXT DOM must be greyed after successful recall');
  assert(aTextEl.textContent.includes('[已撤回]'),'A_TEXT DOM must show [已撤回] tag');
  assert(aTextEl.textContent.includes('2026-12-26 15:00:00')||aTextEl.textContent.includes('admin-x'),
    'A_TEXT DOM must show recalled_at/recalled_by meta: '+aTextEl.textContent.slice(0,300));
  let aTextBtn=aTextEl.querySelector('.recall-btn');
  assert(aTextBtn.disabled && aTextBtn.textContent==='已撤回','A_TEXT recall button must be disabled after success');
  assert(jget('__recallCalls.length')===1,'exactly one recall API call');
  assert.equal(jget('__recallCalls[0].body.msg_id'),'A_TEXT');

  // 40064010 幂等：已撤回 → 前端也视为成功，仍标 [已撤回]
  box().insertAdjacentHTML('beforeend',
    '<div class="msg" data-msgid="A_ALREADY" data-member="M"><div class="m-bubble"><div class="m-head"></div>'
    +'<div class="m-meta"><button class="btn-red recall-btn" data-gid="101" data-goid="GO_A" data-mid="A_ALREADY" onclick="recall(this)">撤回</button></div></div></div>');
  const alreadyEl=document.querySelector('.msg[data-msgid="A_ALREADY"]');
  alreadyEl._msg={msg_id:'A_ALREADY',group_id:'101',group_openid:'GO_A',recalled:false,text:'x',
    images:[],local_paths:[],files:[],voices:[],videos:[],mentioned_openids:[]};
  await run('recall(document.querySelector(".msg[data-msgid=\\"A_ALREADY\\"] .recall-btn"))');
  await tick();
  const alreadyEl2=document.querySelector('.msg[data-msgid="A_ALREADY"]');
  assert(alreadyEl2.classList.contains('recalled'),'40064010 idempotent recall must grey the DOM');
  assert(alreadyEl2.textContent.includes('[已撤回]'),'40064010 idempotent recall must show [已撤回] tag');
  assert(alreadyEl2.querySelector('.recall-btn').disabled,'40064010 idempotent recall must disable button');

  // 40064004 超时：失败 → 不标已撤回、按钮重新可用、alert 提示真实原因
  box().insertAdjacentHTML('beforeend',
    '<div class="msg" data-msgid="A_FILE" data-member="M"><div class="m-bubble"><div class="m-head"></div>'
    +'<div class="m-meta"><button class="btn-red recall-btn" data-gid="101" data-goid="GO_A" data-mid="A_FILE" onclick="recall(this)">撤回</button></div></div></div>');
  const fileEl=document.querySelector('.msg[data-msgid="A_FILE"]');
  fileEl._msg={msg_id:'A_FILE',group_id:'101',group_openid:'GO_A',recalled:false,text:'',
    images:[],local_paths:[],files:[{type:'file',name:'A.pdf',filename:'A.pdf',size:2048,url:'',media:'A.pdf'}],
    voices:[],videos:[],mentioned_openids:[]};
  const alertBefore=events.alerts.length;
  await run('recall(document.querySelector(".msg[data-msgid=\\"A_FILE\\"] .recall-btn"))');
  await tick();
  const fileEl2=document.querySelector('.msg[data-msgid="A_FILE"]');
  assert(!fileEl2.classList.contains('recalled'),'failed recall must NOT grey the DOM');
  assert(!fileEl2.textContent.includes('[已撤回]'),'failed recall must NOT show [已撤回]');
  assert.equal(fileEl2.querySelector('.recall-btn').disabled,false,'failed recall must keep button enabled for retry');
  assert(fileEl2.querySelector('.recall-btn').textContent==='撤回','failed recall must restore button label');
  assert(events.alerts.length===alertBefore+1 && /40064004|撤回/.test(events.alerts[alertBefore]||''),
    'failed recall must alert real reason: '+(events.alerts[alertBefore]||'(none)'));

  console.log('UI GROUP SWITCH CHECKS PASSED');
})().catch(e=>{process.stderr.write(String(e&&e.stack||e)+'\n');process.exitCode=1;});
