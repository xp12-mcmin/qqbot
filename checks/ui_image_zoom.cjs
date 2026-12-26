// 回归：聊天记录 / 引用块里的图片必须能点击放大。
// 之前这些 <img> 只有 onerror，没有 onclick，点了没任何反应（"图片无法放大"）。
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const html=fs.readFileSync('checks/console_fixture.html','utf8');
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\(async function init\(\)\{ checkAuth\(\); \}\)\(\);\s*$/,'');
const {window:parsed,document}=require('linkedom').parseHTML(html);
const H={console,Math,JSON,Date,Promise,String,Object,Number,Error,RegExp,Set,Map,encodeURIComponent,decodeURIComponent,parseInt,isNaN,performance,URL,
  AbortController:class{constructor(){this.signal={}}abort(){}},
  localStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}},
  sessionStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}},
  alert:()=>{},confirm:()=>true,setInterval:()=>1,clearInterval:()=>{},clearTimeout:()=>{},setTimeout:()=>0,
  location:{reload:()=>{}},FileReader:class{},Event:class{},
  fetch:async()=>({json:async()=>({ok:true})}),
  document,window:null,self:null,globalThis:null};
H.window=H;H.self=H;H.globalThis=H;
const ctx=vm.createContext(H);
vm.runInContext(script,ctx,{timeout:3000});
const run=s=>vm.runInContext(s,ctx),get=s=>run(s);

// ---- 1) 聊天记录(forward)里的图片带 onclick ----
const fwdHtml=run(`renderMsg({msg_id:'F1',group_id:'101',group_openid:'OPENID_A',nickname:'云朵',
  time:'12:00:00',type:'forward',text:'',is_bot:false,recalled:false,images:[],local_paths:[],files:[],voices:[],videos:[],
  forwards:[{sender:'小红',text:'看这个',attachments:[{type:'图片',file:'a.jpg',url:'https://x/a.jpg'}]}]})`);
assert(/openLightbox\(null,0,this\)/.test(fwdHtml),'聊天记录里的图片必须带 onclick 才可放大');
const {document:d1}=require('linkedom').parseHTML('<div>'+fwdHtml+'</div>');
const fimg=d1.querySelector('.fwd-img');
assert(fimg,'聊天记录图片应渲染');
assert(fimg.getAttribute('onclick')&&/openLightbox/.test(fimg.getAttribute('onclick')),'图片必须有 openLightbox');
console.log('PASS 聊天记录里的图片可点击放大（onclick 已挂上）');

// ---- 2) 引用块里的图片带 onclick ----
const quoteHtml=run(`renderMsg({msg_id:'Q1',group_id:'101',group_openid:'OPENID_A',nickname:'小明',
  time:'12:00:00',type:'text',text:'看这个',is_bot:false,recalled:false,images:[],local_paths:[],files:[],voices:[],videos:[],
  quoted:{is_quote:true,text:'被引用',ref_msg_idx:'R1',msg_idx:'M1',available:true,
    images:['https://x/q.png'],local_paths:[],files:[],voices:[],videos:[],attachments:[]}})`);
assert(/quote-img[^>]*onclick="openLightbox/.test(quoteHtml),'引用块图片必须带 onclick');
console.log('PASS 引用块里的图片可点击放大');

// ---- 3) openLightbox 对没有 data-list 的图片也能放大自己（兜底） ----
run(`
  // 造一个只有 src、没有 data-list 的图片（模拟聊天记录/引用块图片）
  document.body.insertAdjacentHTML('beforeend','<img id="__bare" src="https://x/bare.png">');
  lightboxList=[]; lightboxIdx=0;
  openLightbox(null,0,document.getElementById('__bare'));
`);
const list=get('lightboxList');
const idx=get('lightboxIdx');
assert(Array.isArray(list)&&list.length===1&&list[0]==='https://x/bare.png',
  '无 data-list 的图片应退化为只预览自己，实际 '+JSON.stringify(list));
assert.equal(idx,0,'索引应为 0');
assert(run("document.getElementById('lightbox').classList.contains('show')"),'lightbox 应显示');
assert.equal(run("document.getElementById('lb-img').src"),'https://x/bare.png','大图应指向被点图片');
console.log('PASS 无 data-list 的图片也能放大（openLightbox 兜底）');

// ---- 4) 多图消息仍可左右切换 ----
run(`
  document.body.insertAdjacentHTML('beforeend','<img id="__multi" src="/api/image?p=a.png" data-list=\\''+JSON.stringify(['/api/image?p=a.png','/api/image?p=b.png'])+'\\' data-i="1">');
  lightboxList=[]; lightboxIdx=0;
  openLightbox(null,0,document.getElementById('__multi'));
`);
assert.equal(get('lightboxList.length'),2,'多图应保留完整列表');
assert.equal(get('lightboxIdx'),1,'应定位到被点的第 2 张');
run('lightboxNav(1);');
assert.equal(get('lightboxIdx'),0,'下一张应循环回第 1 张');
console.log('PASS 多图消息仍可左右切换且定位正确');

// ---- 5) 消息区普通图片仍可放大（不能回归） ----
const normalHtml=run(`renderMsg({msg_id:'N1',group_id:'101',group_openid:'OPENID_A',nickname:'n',
  time:'12:00:00',type:'image',text:'',is_bot:false,recalled:false,images:['https://x/n.png'],local_paths:[],
  files:[],voices:[],videos:[]})`);
assert(/onclick="openLightbox/.test(normalHtml),'普通消息图片必须仍可放大');
console.log('PASS 消息区普通图片放大能力未回归');

console.log('UI IMAGE ZOOM CHECKS PASSED');
