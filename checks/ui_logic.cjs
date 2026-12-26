// Offline frontend logic regression (Node vm + linkedom). No browser or network needed.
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
const events={alerts:[],requests:[]};let sendReply=null;
const ctxHosts={console,Math,JSON,Date,Promise,ArrayBuffer,String,Object,Number,Error,RegExp,Set,Map,encodeURIComponent,decodeURIComponent,parseInt,isNaN,performance,
  localStorage:{getItem:k=>local[k]??null,setItem:(k,v)=>local[k]=String(v),removeItem:k=>delete local[k]},
  sessionStorage:{getItem:k=>sessions[k]??null,setItem:(k,v)=>sessions[k]=String(v),removeItem:k=>delete sessions[k]},
  alert:t=>events.alerts.push(String(t)),confirm:()=>true,setInterval:()=>1,clearInterval:()=>{},clearTimeout:()=>{},setTimeout:(f,t)=>{return 0;},
  location:{reload:()=>{}},FileReader:class{readAsDataURL(f){this.result=(f&&f.__dataUrl)||'data:application/octet-stream;base64,AA==';if(this.onload)this.onload();}},fetch:async()=>({json:async()=>({ok:true})}),document,window:null,self:null,globalThis:null,
  Event:class{constructor(type){this.type=type}},encodeURIComponent,decodeURIComponent,parseInt,isNaN,performance};
ctxHosts.window=ctxHosts;ctxHosts.self=ctxHosts;ctxHosts.globalThis=ctxHosts;
const ctx=vm.createContext(ctxHosts);
vm.runInContext(script,ctx,{timeout:3000});
const run=s=>vm.runInContext(s,ctx), get=s=>run(s);
const jget=expr=>JSON.parse(run(`JSON.stringify(${expr})`));
run(`load=async function(){}; syncMuteStatus=async function(){}; loadGroups=async function(){}; checkAuth=async function(){};`);
run(`let __fakeApi=async function(url,opt){window.__events.requests.push({url:url.split('?')[0],body:opt&&opt.body?JSON.parse(opt.body):null}); if(url.indexOf('/api/send')===0) return window.__sendReply(); return {ok:true, groups:[], messages:[]};}; api=__fakeApi;`);
ctxHosts.__events=events;ctxHosts.__sendReply=()=>({ok:true});
ctxHosts.__setSendReply=f=>{ctxHosts.__sendReply=f;};
run(`var __input=document.getElementById('sendText');`);
const setVal=(v,start=v.length,end=start)=>{run(`__input.value=${JSON.stringify(v)}; __input.setSelectionRange(${start},${end}); lastInputValue=${JSON.stringify(v)};`);};
const typeInput=(v,start=v.length,end=start)=>{run(`__input.value=${JSON.stringify(v)}; __input.setSelectionRange(${start},${end}); syncMentions();`);};
const OID='ROBOT1.0_FULL_MEMBER_OPENID_0123456789a/tail==', OID2='MEMBER2_FULL_OPEN_ID_ABCDEFGHIJKLMNOPQRSTUVWX';
run(`currentGroup='101'; currentGroupOpenid='OPENID_A'; atList=[]; lastInputValue=''; drafts={};`);
// 1) Cursor insertion, multiple mentions, and edits shifting spans.
setVal('你好世界',2,2);
run(`atMember({dataset:{oid:${JSON.stringify(OID)},nick:'小红'}})`);
assert.equal(input.value,'你好@小红世界'); assert.equal(get('atList.length'),1);
assert.equal(get('atList[0].start'),2); assert.equal(get('atList[0].end'),5);
run(`__input.setSelectionRange(2,2); lastInputValue=__input.value; atMember({dataset:{oid:${JSON.stringify(OID2)},nick:'小蓝'}})`);
assert.equal(input.value,'你好@小蓝@小红世界'); assert.deepEqual(jget('atList.map(a=>a.oid)'),[OID2,OID]);
assert.deepEqual(jget('atList.map(a=>[a.start,a.end])'),[[2,5],[5,8]]);
// insert before mentions shifts both
typeInput('前你好@小蓝@小红世界',0,0);
assert.deepEqual(jget('atList.map(a=>[a.start,a.end])'),[[3,6],[6,9]]);
// insert between mentions shifts second
typeInput('前你好@小蓝X@小红世界',6,6);
assert.deepEqual(jget('atList.map(a=>[a.start,a.end])'),[[3,6],[7,10]]);
// delete the first @mention token -> only that mention removed
typeInput('前你好X@小红世界',3,6);
assert.deepEqual(jget('atList.map(a=>a.oid)'),[OID]);
assert.deepEqual(jget('atList.map(a=>[a.start,a.end])'),[[4,7]]);
assert.equal(input.value[get('atList[0].start')],'@');
// ordinary text edit does not clear mention
typeInput('前你好X@小红世界!',7,7);
assert.equal(get('atList.length'),1);
// 2) Draft isolation keyed by group_openid even if numeric group_id collides.
run(`atList=[]; setSelection=null; __input.value='A 草稿'; __input.setSelectionRange(4,4); lastInputValue='A 草稿'; atMember({dataset:{oid:${JSON.stringify(OID)},nick:'小红'}})`);
run('saveDraft()');
run(`selectGroup('101','OPENID_B')`); // same numeric group_id, different openid
assert.equal(input.value,''); assert.equal(get('atList.length'),0);
typeInput('B 草稿'); run('saveDraft()');
run(`selectGroup('101','OPENID_A')`);
assert.equal(input.value,'A 草稿@小红'); assert.equal(get('atList.length'),1);
run(`selectGroup('101','OPENID_B')`); assert.equal(input.value,'B 草稿');
// 3) Async send success clears only the originating group's draft, not currently viewed group.
let releaseSend; const sendPromise=new Promise(r=>releaseSend=r);
ctxHosts.__sendReply=()=>sendPromise;
run(`selectGroup('101','OPENID_A'); atList=[]; __input.value='A 待发送'; lastInputValue='A 待发送';`);
const pending=run('doSend()');
assert.equal(get('sending'),true);
run(`selectGroup('101','OPENID_B')`); typeInput('B 新草稿');
assert.equal(input.value,'B 新草稿');
releaseSend({ok:true});
pending.then(async()=>{
  assert.equal(input.value,'B 新草稿');
  assert.equal(run("document.getElementById('sendMsg').textContent"),'已发送到当前群');
  run(`selectGroup('101','OPENID_A')`); assert.equal(input.value,''); assert.equal(get('atList.length'),0);
  // 3b) Image-only send also resolves `results` outside the image branch (the old ReferenceError).
  run(`pendingImages=[{id:9001,dataUrl:'data:image/png;base64,AA==',filename:'test.png'}];
    api=async function(url,opt){ if(url.indexOf('/api/send_image')===0) return {ok:true,results:[{index:0,ok:true,msg_seq:1}]}; return {ok:false,error:'unexpected'}; };`);
  await run('doSend()');
  assert.equal(run("document.getElementById('sendMsg').textContent"),'已发送图片到原群');
  assert.equal(get('pendingImages.length'),0); assert.equal(get('sending'),false);
  // 3c) Multi-image batch: all 3 images go to backend in ONE request; all-success clears array + preview DOM.
  run(`pendingImages=[{id:9101,dataUrl:'data:image/png;base64,AA==',filename:'a.png'},{id:9102,dataUrl:'data:image/png;base64,AA==',filename:'b.png'},{id:9103,dataUrl:'data:image/png;base64,AA==',filename:'c.png'}]; renderImgPreviews();
    window.__batchBodies=[]; window.__batchCalls=0;
    api=async function(url,opt){ if(url.indexOf('/api/send_image')===0){ window.__batchCalls++; window.__batchBodies.push(JSON.parse(opt.body)); return {ok:true,results:[{index:0,ok:true,msg_seq:11},{index:1,ok:true,msg_seq:12},{index:2,ok:true,msg_seq:13}]}; } return {ok:false,error:'unexpected'}; };`);
  await run('doSend()');
  assert.equal(get('__batchCalls'),1,'one batch request carries the whole image array');
  assert.equal(jget('__batchBodies[0].images.length'),3);
  assert.deepEqual(jget('__batchBodies[0].images.map(function(i){return i.filename;})'),['a.png','b.png','c.png']);
  assert.equal(get('pendingImages.length'),0);
  assert.equal(run("document.getElementById('imgPreviews').innerHTML"),'');
  assert.equal(run("document.querySelector('.sendbar .btn-green').disabled"),false);
  assert.equal(run("document.getElementById('sendMsg').textContent"),'已发送图片到原群');
  // 3d) Partial failure: only failed image stays in pendingImages + preview DOM, message shows counts.
  run(`pendingImages=[{id:9201,dataUrl:'data:image/png;base64,AA==',filename:'a.png'},{id:9202,dataUrl:'data:image/png;base64,AA==',filename:'b.png'},{id:9203,dataUrl:'data:image/png;base64,AA==',filename:'c.png'}]; renderImgPreviews();
    api=async function(url,opt){ if(url.indexOf('/api/send_image')===0) return {ok:false,error:'x',results:[{index:0,ok:true,msg_seq:21},{index:1,ok:false,error:'图片过大：21.0 MB，QQ 官方图片上传上限为 20 MB',msg_seq:22},{index:2,ok:true,msg_seq:23}]}; return {ok:false,error:'unexpected'}; };`);
  await run('doSend()');
  assert.deepEqual(jget('pendingImages.map(function(i){return i.id;})'),[9202]);
  assert.match(run("document.getElementById('sendMsg').textContent"),/^已发送 2 张，1 张失败：图片过大/);
  const previewHtml=run("document.getElementById('imgPreviews').innerHTML");
  assert(previewHtml.includes('data-id="9202"'));
  assert(!previewHtml.includes('data-id="9201"') && !previewHtml.includes('data-id="9203"'));
  assert.equal(get('sending'),false);
  // 3e) While a batch is in flight, the send button is disabled and a second doSend is ignored.
  let releaseBatch; const batchWait=new Promise(r=>releaseBatch=r);
  ctxHosts.__batchWait=()=>batchWait;
  run(`pendingImages=[{id:9301,dataUrl:'data:image/png;base64,AA==',filename:'a.png'},{id:9302,dataUrl:'data:image/png;base64,AA==',filename:'b.png'}]; renderImgPreviews();
    window.__inflightCalls=0;
    api=async function(url,opt){ if(url.indexOf('/api/send_image')===0){ window.__inflightCalls++; return await window.__batchWait(); } return {ok:false,error:'unexpected'}; };`);
  const inflight=run('doSend()');
  const sendBtn=run("document.querySelector('.sendbar .btn-green')");
  assert.equal(sendBtn.disabled,true);
  assert.equal(sendBtn.textContent,'发送中...');
  await run('doSend()');
  assert.equal(get('__inflightCalls'),1,'duplicate submit while sending must be ignored');
  assert.equal(get('sending'),true);
  releaseBatch({ok:true,results:[{index:0,ok:true,msg_seq:31},{index:1,ok:true,msg_seq:32}]});
  await inflight;
  assert.equal(get('sending'),false);
  assert.equal(sendBtn.disabled,false);
  assert.equal(get('pendingImages.length'),0);
  assert.equal(run("document.getElementById('imgPreviews').innerHTML"),'');
  // 3f) Text + 3 images are submitted together and cleared together after the single Markdown message succeeds.
  typeInput('**标题** 一条消息');
  run(`pendingImages=[{id:9401,dataUrl:'data:image/png;base64,AA==',filename:'a.png'},{id:9402,dataUrl:'data:image/png;base64,AA==',filename:'b.png'},{id:9403,dataUrl:'data:image/png;base64,AA==',filename:'c.png'}]; renderImgPreviews();
    window.__comboCalls=[];
    api=async function(url,opt){ window.__comboCalls.push(url.split('?')[0]); if(url.indexOf('/api/send_image')===0){ window.__comboBody=JSON.parse(opt.body); return {ok:true,mode:'markdown',text_sent:true,results:[{index:0,ok:true,msg_seq:1},{index:1,ok:true,msg_seq:1},{index:2,ok:true,msg_seq:1}]}; } return {ok:false,error:'unexpected /api/send call'}; };`);
  await run('doSend()');
  assert.deepEqual(jget('__comboCalls'),['/api/send_image'],'text+images must be ONE request (no /api/send)');
  assert.equal(jget('__comboBody.text'),'**标题** 一条消息');
  assert.equal(jget('__comboBody.images.length'),3);
  assert.equal(get('pendingImages.length'),0);
  assert.equal(run("document.getElementById('imgPreviews').innerHTML"),'');
  assert.equal(input.value,'','input text must be cleared after combined Markdown success');
  assert.equal(run("document.getElementById('sendMsg').textContent"),'已发送到当前群');
  // 3f-2) @ only + image: frontend strips placeholder -> text '' but must still send at_openids once; text_sent clears @/input.
  run(`window.__atOnlyBody=null; window.__atOnlyOid='ROBOT1.0_FULL_MEMBER_OPENID_AT_ONLY==';
    document.getElementById('sendText').value='@小红';
    atList=[{oid:window.__atOnlyOid,placeholder:'@小红',start:0,end:3}]; lastInputValue='@小红';
    saveDraft();
    pendingImages=[{id:9451,dataUrl:'data:image/png;base64,AA==',filename:'at.png'}]; renderImgPreviews();
    api=async function(url,opt){ if(url.indexOf('/api/send_image')===0){ window.__atOnlyBody=JSON.parse(opt.body); return {ok:true,mode:'markdown',text_sent:true,results:[{index:0,ok:true,msg_seq:1}]}; } return {ok:false,error:'unexpected /api/send call'}; };`);
  await run('doSend()');
  assert.equal(jget('__atOnlyBody.text'),'','@ placeholder stripped from display text');
  assert.deepEqual(jget('__atOnlyBody.at_openids'),[get('__atOnlyOid')],'@ only + image must still submit at_openids');
  assert.equal(jget('__atOnlyBody.images.length'),1);
  assert.equal(input.value,'','@ only + image success must clear the @ placeholder text');
  assert.equal(get('atList.length'),0,'@ mention entry must be cleared after text+@ was sent');
  assert.equal(get('pendingImages.length'),0);
  assert.equal(run("document.getElementById('sendMsg').textContent"),'已发送到当前群','@+image success must not be reported as image-only');
  // 3g) Partial failure with text_sent: sent images/text cleared, only failed image stays.
  typeInput('部分失败文字');
  run(`pendingImages=[{id:9501,dataUrl:'data:image/png;base64,AA==',filename:'a.png'},{id:9502,dataUrl:'data:image/png;base64,AA==',filename:'b.png'},{id:9503,dataUrl:'data:image/png;base64,AA==',filename:'c.png'}]; renderImgPreviews();
    api=async function(url,opt){ if(url.indexOf('/api/send_image')===0) return {ok:false,mode:'markdown',text_sent:true,results:[{index:0,ok:true,msg_seq:1},{index:1,ok:false,error:'图片过大：21.0 MB，QQ 官方图片上传上限为 20 MB'},{index:2,ok:true,msg_seq:1}]}; return {ok:false,error:'unexpected'}; };`);
  await run('doSend()');
  assert.deepEqual(jget('pendingImages.map(function(i){return i.id;})'),[9502]);
  assert(run("document.getElementById('imgPreviews').innerHTML").includes('data-id="9502"'));
  assert.equal(input.value,'','text was sent with the Markdown message so input must be cleared');
  assert.match(run("document.getElementById('sendMsg').textContent"),/^已发送 2 张，1 张失败：图片过大/);
  // 3h) Whole request failed (text_sent=false): text and all images stay in the input for retry.
  typeInput('保留的文字');
  run(`pendingImages=[{id:9601,dataUrl:'data:image/png;base64,AA==',filename:'a.png'},{id:9602,dataUrl:'data:image/png;base64,AA==',filename:'b.png'}]; renderImgPreviews();
    api=async function(url,opt){ if(url.indexOf('/api/send_image')===0) return {ok:false,error:'网络错误',text_sent:false}; return {ok:false,error:'unexpected'}; };`);
  await run('doSend()');
  assert.equal(get('pendingImages.length'),2);
  assert.equal(input.value,'保留的文字');
  assert.match(run("document.getElementById('sendMsg').textContent"),/^已发送 0 张，2 张失败：网络错误；文字未发送，已保留在输入框/);
  assert.equal(get('sending'),false);
  // 3i) File URL send: success clears the URL input; failure keeps it with the Tencent reason.
  run(`__fileUrlInput=document.getElementById('fileUrlInput'); __fileUrlInput.value='https://example.com/a.pdf';
    window.__fileCalls=[];
    api=async function(url,opt){ window.__fileCalls.push({url:url.split('?')[0],body:JSON.parse(opt.body)}); if(url.indexOf('/api/send_file')===0) return {ok:true,file_name:'a.pdf',file_size:1234,msg_id:'FILE_MSG_ID_1'}; return {ok:false,error:'unexpected'}; };`);
  await run("sendFileUrlRequest('https://example.com/a.pdf')");
  assert.equal(get('__fileUrlInput.value'),'','file URL input must be cleared on success');
  assert.equal(jget('__fileCalls[0].body.url'),'https://example.com/a.pdf');
  assert.equal(jget('__fileCalls[0].body.group_openid'),'OPENID_A');
  assert.match(run("document.getElementById('sendMsg').textContent"),/文件已发送：a\.pdf/);
  assert.equal(get('sending'),false);
  run("__fileUrlInput.value='https://example.com/bad.pdf'; api=async function(url,opt){ if(url.indexOf('/api/send_file')===0) return {ok:false,error:'HTTP 400 [850026] 下载原始文件失败'}; return {ok:false,error:'unexpected'}; };");
  await run("sendFileUrlRequest('https://example.com/bad.pdf')");
  assert.equal(get('__fileUrlInput.value'),'https://example.com/bad.pdf','input kept on failure');
  assert.match(run("document.getElementById('sendMsg').textContent"),/850026/);
  run("__fileUrlInput.value='ftp://x'; api=async function(){ throw new Error('should not call'); };");
  await run("sendFileUrlRequest('ftp://x')");
  assert.match(run("document.getElementById('sendMsg').textContent"),/http/);
  // 3j) Local file/voice object: all data submitted, status shown; success clears picker value.
  run(`window.__objCalls=[]; __filePickEl=document.getElementById('filePick'); __filePickEl.value='a.pdf';
    api=async function(url,opt){ window.__objCalls.push({url:url.split('?')[0],body:JSON.parse(opt.body)}); if(url.indexOf('/api/send_file')===0) return {ok:true,file_name:'a.pdf',file_size:5,msg_id:'FILE_MSG_ID_2'}; if(url.indexOf('/api/send_voice')===0) return {ok:true,notice:'语音超限，已转文件发送',file_name:'hello.mp3',file_size:42,msg_id:'VOICE_MSG_ID_1'}; return {ok:false,error:'unexpected'}; };`);
  run("fileToSendFile({files:[{name:'a.pdf',__dataUrl:'data:application/pdf;base64,JVBERi0='}],value:'a.pdf'})");
  await new Promise(r=>setImmediate(r));
  assert.equal(get('__objCalls[0].url'),'/api/send_file');
  assert.match(jget('__objCalls[0].body.file_data'),/^data:application\/pdf/);
  assert.equal(jget('__objCalls[0].body.filename'),'a.pdf');
  assert.match(run("document.getElementById('sendMsg').textContent"),/文件已发送/);
  run("fileToSendVoice({files:[{name:'hello.mp3',__dataUrl:'data:audio/mpeg;base64,SUQz'}],value:'hello.mp3'})");
  await new Promise(r=>setImmediate(r));
  assert.equal(get('__objCalls[1].url'),'/api/send_voice');
  assert.equal(jget('__objCalls[1].body.filename'),'hello.mp3');
  assert.match(run("document.getElementById('sendMsg').textContent"),/语音超限，已转文件发送/);
  // 3k) Busy lock: file/voice buttons cannot double-submit while a send is in flight.
  run("window.__busyCalls=0; sending=true; api=async function(){ window.__busyCalls++; return {ok:true}; };");
  const busyRes=await run("sendFileUrlRequest('https://example.com/z.pdf')");
  assert.equal(busyRes,false); assert.equal(get('__busyCalls'),0);
  run('sending=false');
  // 4) Error maps + recall failure/success update only on r.ok.
  assert.match(run("mapRecallErrorToMessage('err_code=40064004')"),/超/);
  assert.match(run("mapRecallErrorToMessage('err_code=40064010')"),/已撤回/);
  assert.match(run("mapRecallErrorToMessage('err_code=40062003')"),/无权限/);
  assert.match(run("mapErrorToMessage('HTTP 403 err_code=40034105')"),/群未开启机器人主动发言权限/);
  // 3l) Only-@ (no other text) is allowed to send; the frontend must not block it before /api/send.
  run(`__atOnlyInput=document.getElementById('sendText'); __atOnlyInput.value='@小红'; atList=[]; pendingImages=[]; renderImgPreviews();
    atList=[{oid:${JSON.stringify(OID)},placeholder:'@小红',start:0,end:3}]; lastInputValue='@小红'; saveDraft();`);
  run("var __atOnlyCalls=[]; api=async function(url,opt){ __atOnlyCalls.push({url:url.split('?')[0],body:opt&&opt.body?JSON.parse(opt.body):null}); if(url.indexOf('/api/send')===0) return {ok:true}; return {ok:false,error:'unexpected'}; };");
  await run('doSend()');
  assert.equal(jget('__atOnlyCalls.length'),1,'only-@ must reach /api/send, got '+jget('__atOnlyCalls.length'));
  assert.equal(jget('__atOnlyCalls[0].url'),'/api/send','only-@ uses /api/send, not /api/send_image');
  assert.equal(jget('__atOnlyCalls[0].body.text'),'','other words removed, @ placeholder stays out of text');
  assert.equal(jget('__atOnlyCalls[0].body.at_openids.length'),1,'@ openid must be submitted');
  assert.equal(input.value,'','success clears the @ draft');
  run(`var __recalled=false, __recMeta='', __tag=[], __fakeBtn={disabled:false,textContent:'撤回',dataset:{gid:'101',goid:'OPENID_A',mid:'M1'},
    closest:()=>({classList:{add:k=>{if(k==='recalled')__recalled=true;}},_msg:{recalled:false}}),
    parentElement:{querySelectorAll:()=>[],insertAdjacentHTML:(p,h)=>__tag.push(h)}};
    __recallReply={ok:false,error:'HTTP 400 [11244] err_code=40064004 timeout'};
    api=async function(url,opt){return window.__recallReply;};`);
  await run('recall(__fakeBtn)');
  assert.equal(get('__recalled'),false); assert.equal(get('__fakeBtn.disabled'),false);
  assert.match(events.alerts.at(-1),/40064004/);
  run(`__recallReply={ok:true}; __fakeBtn.closest=()=>({classList:{add:k=>{if(k==='recalled')__recalled=true;}},_msg:{recalled:true}});`);
  await run('recall(__fakeBtn)');
  assert.equal(get('__recalled'),true); assert.equal(get('__fakeBtn.disabled'),true); assert.equal(get('__fakeBtn.textContent'),'已撤回');
  // 5) Full message ID is collapsed behind a tiny "详情" control; copy only after expansion.
  const MID='ROBOT1.0_VERY_LONG_FULL_MESSAGE_ID_0123456789abcdefghijklmnopqrstuvwxyz';
  const rendered=run(`renderMsg({msg_id:${JSON.stringify(MID)},group_id:'101',group_openid:'OPENID_A',nickname:'小红',time:new Date().toTimeString().slice(0,8),type:'text',text:'你好',is_bot:false,recalled:false,member_openid:${JSON.stringify(OID)},user_id:'1'})`);
  assert(!rendered.includes('ID: '+MID),'full ID must not be displayed in metadata');
  const {document:rd}=parseHTML('<div>'+rendered+'</div>');
  const details=rd.querySelector('details.msg-id-details');
  assert(details && !details.hasAttribute('open'));
  assert.equal(details.querySelector('summary').textContent,'详情');
  assert.equal(details.querySelector('code.msg-id-full').textContent,MID);
  assert(details.querySelector('button.copy-id-btn'));
  const msgEl=rd.querySelector('.msg');
  assert.equal(msgEl.getAttribute('data-msgid'),MID);
  assert(rendered.includes('data-mid="'+MID+'"'),'recall must still use the full backend message id');
  let copied='';
  ctxHosts.__copied=v=>{copied=v;};
  run(`navigator={clipboard:{writeText:function(v){window.__copied(v);return Promise.resolve();}}};window.isSecureContext=true;`);
  run(`var __copyBtn={textContent:'复制ID',closest:()=>({querySelector:()=>({textContent:${JSON.stringify(MID)}})})};`);
  await run('copyMsgId(__copyBtn)');
  await new Promise(r=>setImmediate(r));
  assert.equal(copied,MID); assert.equal(get('__copyBtn.textContent'),'已复制');
  // 6) Official group Markdown @ tag renders as a real @昵称 in the console, never raw markup.
  run(`openidNameMap[${JSON.stringify(OID)}]='小红';`);
  assert.equal(run(`renderAtText('<qqbot-at-user id="${OID}" /> 欢迎')`),'@小红 欢迎');
  const newTagText='<qqbot-at-user id="'+OID+'" /> 欢迎';
  const renderedTagged=run(`renderMsg({msg_id:'TAGMSG',group_id:'101',group_openid:'OPENID_A',nickname:'云朵',time:new Date().toTimeString().slice(0,8),type:'text',text:${JSON.stringify(newTagText)},is_bot:true,recalled:false,mentioned_openids:[${JSON.stringify(OID)}],mentions:[{openid:${JSON.stringify(OID)},member_openid:${JSON.stringify(OID)},nickname:'小红'}],images:[],local_paths:[]})`);
  assert(!renderedTagged.includes('at-preview'),'new tag in text must not render a duplicate mention banner');
  assert(!renderedTagged.includes('&lt;qqbot-at-user'),'console message body must not expose raw tag markup');
  // 6b) File messages render with explicit [文件] label + icon + filename + size (never bare name/plain text).
  const renderedFile=run(`renderMsg({msg_id:'FILEMSG1',group_id:'101',group_openid:'OPENID_A',nickname:'云朵',time:new Date().toTimeString().slice(0,8),type:'file',text:'',is_bot:true,recalled:false,files:[{type:'file',name:'报告.pdf',filename:'报告.pdf',size:2048,url:'',media:'报告.pdf'}]})`);
  const fd=parseHTML('<div>'+renderedFile+'</div>').document;
  const fitems=fd.querySelectorAll('.file-item');
  assert.equal(fitems.length,1);
  assert(fitems[0].textContent.includes('📎 [文件] 报告.pdf (2KB)'),'file label must be [文件] name (size), got: '+fitems[0].textContent);
  assert(!fitems[0].textContent.startsWith('报告.pdf'),'file name must not render as bare text');
  assert.equal(fitems[0].getAttribute('data-file-type'),'file');
  // 6c) Mixed multi-file + text + image: each renders by its own type (file not collapsed into pure text).
  const renderedMixed=run(`renderMsg({msg_id:'FILEMSG2',group_id:'101',group_openid:'OPENID_A',nickname:'云朵',time:new Date().toTimeString().slice(0,8),type:'file',text:'两个文件 + 图片说明',is_bot:true,recalled:false,files:[{type:'file',filename:'a.txt',size:12,url:''},{type:'file',filename:'b.zip',size:4096,url:'https://example.com/b.zip'}],images:['https://example.com/x.png'],local_paths:[]})`);
  const md=parseHTML('<div>'+renderedMixed+'</div>').document;
  assert.equal(md.querySelectorAll('.file-item').length,2);
  assert(md.querySelectorAll('.file-item')[0].textContent.includes('[文件] a.txt (12B)'));
  assert(md.querySelectorAll('.file-item')[1].textContent.includes('[文件] b.zip (4KB)'));
  assert.equal(md.querySelectorAll('.imgs img').length,1,'mixed image should still render as image');
  assert(md.querySelector('.t').textContent.includes('两个文件 + 图片说明'),'text should still render');
  // 6d) A file-type record without files list still shows the [文件] placeholder, not plain text.
  const renderedFileEmpty=run(`renderMsg({msg_id:'FILEMSG3',group_id:'101',group_openid:'OPENID_A',nickname:'云朵',time:new Date().toTimeString().slice(0,8),type:'file',text:'',is_bot:true,recalled:false,files:[],images:[],voices:[],videos:[]})`);
  assert(renderedFileEmpty.includes('📎 [文件] 文件'),'file type without entries needs a [文件] placeholder');
  // 6e) Video message renders "[视频] 标题/文件名" + source link, never empty text or a broken image.
  const renderedVideo=run(`renderMsg({msg_id:'VIDMSG1',group_id:'101',group_openid:'OPENID_A',nickname:'云朵',time:new Date().toTimeString().slice(0,8),type:'video',text:'',is_bot:true,recalled:false,videos:[{url:'',link:'https://www.bilibili.com/video/BV1xx411c7mD',title:'【B站】测试视频标题',file:'BV1xx411c7mD.mp4',size:1048576,duration:0}],images:[],files:[],voices:[]})`);
  const vd=parseHTML('<div>'+renderedVideo+'</div>').document;
  assert(vd.querySelector('.voice'), 'video placeholder should render');
  const vt=vd.querySelector('.voice').textContent;
  assert(vt.includes('🎬 [视频] 【B站】测试视频标题'), 'video label must include [视频] title, got: '+vt);
  assert(vt.includes('1.0MB'), 'video size shown: '+vt);
  const va=vd.querySelector('.voice a.vid-link');
  assert(va && va.getAttribute('href')==='https://www.bilibili.com/video/BV1xx411c7mD', 'video source link should be a direct link');
  assert.equal(vd.querySelectorAll('.imgs img').length,0,'video must not render a broken image');
  const renderedVideoEmpty=run(`renderMsg({msg_id:'VIDMSG2',group_id:'101',group_openid:'OPENID_A',nickname:'云朵',time:new Date().toTimeString().slice(0,8),type:'video',text:'',is_bot:true,recalled:false,videos:[]})`);
  assert(renderedVideoEmpty.includes('🎬 [视频]'),'video type without entries still shows placeholder');
  // 7) Unexpected send exceptions show a friendly message, log the real stack, and keep the draft.
  typeInput('异常测试',4,4);
  run(`window.__errLogs=[]; console.error=function(){window.__errLogs.push(Array.prototype.map.call(arguments,function(x){return String(x);}).join(' '));};
    pendingImages=[];
    api=async function(){throw new Error('results is not defined');};`);
  await run('doSend()');
  const friendly=run("document.getElementById('sendMsg').textContent");
  // 发送过程异常时结果未知（请求可能已到达后端）→ 提示"结果未知/正在核对"，并刷新对账；
  // 关键是不能长期停在"发送中"，也不能把内部变量名暴露给用户。
  assert.match(friendly,/发送|未知|核对/);
  assert(!/results|is not defined|ReferenceError|TypeError/.test(friendly),'UI must not expose internal variable names');
  assert(jget('__errLogs').join('\n').includes('results is not defined'));
  assert.equal(get('sending'),false); assert.equal(input.value,'异常测试');
  assert(!/发送中/.test(run("document.querySelector('.sendbar .btn-green').textContent")),
    '发送异常后按钮不能停留在"发送中"');
  console.log('UI LOGIC CHECKS PASSED');
  console.log(JSON.stringify({mentioned_after_edit:[OID],draft_b_after_a_send:'B 新草稿'}));
}).catch(e=>{process.stderr.write(String(e&&e.stack||e)+'\n');process.exitCode=1});
