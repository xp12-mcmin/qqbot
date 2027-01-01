// 回归：中控台引用图片缩略图不闪、临时URL失效回退本地缓存、文字引用正常。
// 直接用 web_panel.INDEX_HTML 里的真实脚本（而非旧 fixture），避免测试与线上代码脱节。
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const linkedomPath=process.env.NODE_PATH
  ? require('path').join(process.env.NODE_PATH,'linkedom')
  : 'C:/Users/xp123/AppData/Roaming/npm/node_modules/openclaw/node_modules/linkedom';
const {parseHTML}=require(linkedomPath);

// 从 web_panel.py 提取 INDEX_HTML 三引号字符串（原样，不做额外转义）
const py=fs.readFileSync('web_panel.py','utf8');
const a=py.indexOf('INDEX_HTML = """'), b=py.indexOf('"""',a+16);
assert.ok(a>=0 && b>a, 'INDEX_HTML 未找到');
const html=py.slice(a+16,b);
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1]
  .replace(/\\\\/g,'\\')   // INDEX_HTML 里的 JS 正则按 Python 三引号源码保存，双反斜杠即实际 JS 单反斜杠
  .replace(/\(async function init\(\)\{ checkAuth\(\); \}\)\(\);\s*$/,'');
const {document}=parseHTML(html);

const H={console,Math,JSON,Date,Promise,String,Object,Number,Error,RegExp,Set,Map,
  encodeURIComponent,decodeURIComponent,parseInt,isNaN,performance,URL,
  AbortController:class{constructor(){this.signal={}}abort(){}},
  localStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}},
  sessionStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}},
  alert:()=>{},confirm:()=>true,setInterval:()=>1,clearInterval:()=>{},clearTimeout:()=>{},setTimeout:()=>0,
  location:{reload:()=>{}},FileReader:class{},Event:class{},
  fetch:async()=>({json:async()=>({ok:true})}),
  document,window:null,self:null,globalThis:null};
H.window=H;H.self=H;H.globalThis=H;
const ctx=vm.createContext(H);
vm.runInContext(script,ctx,{timeout:5000});
const run=s=>vm.runInContext(s,ctx);

const msgsBox=document.getElementById('msgs');
assert.ok(msgsBox,'msgs 容器存在');

// 1) 引用图片回复：渲染缩略图 + 本地缓存路径 + 文字引用
const TEMP='https://multimedia.nt.qq.com.cn/download?expired=1';
const LOCAL='static/media/quote_123.png';
const imgReply={msg_id:'MSG_IMG_QUOTE',group_id:'101',group_openid:'OPENID_A',
  nickname:'云朵',time:'12:00:01',type:'text',text:'收到啦',is_bot:false,recalled:false,
  images:[],local_paths:[],files:[],voices:[],videos:[],
  quoted:{is_quote:true,available:true,sender:'小红',text:'这张图好看吗',
    images:[TEMP],local_paths:[LOCAL],image_local_paths:{[TEMP]:LOCAL},attachments:[]}};
const textReply={msg_id:'MSG_TXT_QUOTE',group_id:'101',group_openid:'OPENID_A',
  nickname:'云朵',time:'12:00:02',type:'text',text:'同意',is_bot:false,recalled:false,
  images:[],local_paths:[],files:[],voices:[],videos:[],
  quoted:{is_quote:true,available:true,sender:'小红',text:'今天天气不错',images:[],local_paths:[],attachments:[]}};

run(`currentGroup='101'; currentGroupOpenid='OPENID_A'; lastFilterGroup='OPENID_A';
  renderedIds={}; renderedMessageSig={}; renderedQuoteSig={}; messagesById={}; imageUrlMap={};
  document.getElementById('msgs').innerHTML='';`);
// 用真实 renderMsg 渲染两条，模拟全量首载
for(const m of [imgReply,textReply]){
  const htmlOut=run(`JSON.stringify(renderMsg(${JSON.stringify(m)}))`);
  msgsBox.insertAdjacentHTML('beforeend', JSON.parse(htmlOut));
}
let imgNode=msgsBox.querySelector('.msg[data-msgid="MSG_IMG_QUOTE"] .quote-img');
assert.ok(imgNode,'引用消息必须渲染 .quote-img 缩略图');
assert.equal(imgNode.dataset.local,'/api/image?sid=&p='+encodeURIComponent(LOCAL),'临时URL应带本地缓存回退');
assert.equal(imgNode.dataset.qimg,'1','标记引用图片，失败时走专用回退');
assert.ok(msgsBox.querySelector('.msg[data-msgid="MSG_IMG_QUOTE"] .quote-text').textContent.includes('这张图好看吗'),'引用文字正常');
assert.ok(msgsBox.querySelector('.msg[data-msgid="MSG_TXT_QUOTE"] .quote-text').textContent.includes('今天天气不错'),'纯文字引用正常');
assert.equal(msgsBox.querySelectorAll('.msg[data-msgid="MSG_TXT_QUOTE"] .quote-img').length,0,'纯文字引用不应有图片');
console.log('PASS 引用图片缩略图 + 本地缓存回退 + 文字引用正常');

// 2) 模拟 0.3s 局部刷新：同一批消息反复 applyMessageState，DOM 节点绝不重建，图片 src 不闪
const beforeNode=imgNode;
const beforeSrc=imgNode.getAttribute('src');
const sigImg=JSON.stringify([false,'',[],'收到啦',[]]);
const sigTxt=JSON.stringify([false,'',[],'同意',[]]);
const qSigImg=run(`renderedQuoteSig['MSG_IMG_QUOTE']`), qSigTxt=run(`renderedQuoteSig['MSG_TXT_QUOTE']`);
run(`Object.assign(renderedMessageSig,{'MSG_IMG_QUOTE':${JSON.stringify(sigImg)},'MSG_TXT_QUOTE':${JSON.stringify(sigTxt)}});
  Object.assign(renderedQuoteSig,{'MSG_IMG_QUOTE':${JSON.stringify(qSigImg)},'MSG_TXT_QUOTE':${JSON.stringify(qSigTxt)}});
  applyMessageState(document.getElementById('msgs'), ${JSON.stringify(imgReply)});
  applyMessageState(document.getElementById('msgs'), ${JSON.stringify(textReply)});`);
imgNode=msgsBox.querySelector('.msg[data-msgid="MSG_IMG_QUOTE"] .quote-img');
assert.strictEqual(imgNode,beforeNode,'局部刷新必须保留已渲染引用图片 DOM，不重建');
assert.equal(imgNode.getAttribute('src'),beforeSrc,'图片 src 未变化，不闪烁');
console.log('PASS 0.3s 局部刷新不重建已渲染消息/引用 DOM，图片节点保留');

// 3) 临时 URL 失效 → 自动切本地缓存 → 再失败显示"图片不可用"，不循环
const failed={dataset:{qimg:'1',f:'',local:imgNode.dataset.local,dead:imgNode.dataset.dead,fb:TEMP},src:TEMP};
H.window.__qFail=failed;
run(`imgFail(window.__qFail);`);
assert.equal(failed.dataset.f,'local');
assert.equal(failed.src,imgNode.dataset.local,'先回退本地缓存路径');
run(`imgFail(window.__qFail);`);
assert.equal(failed.dataset.f,'dead');
assert.ok(failed.src.includes(encodeURIComponent('图片不可用')),'终态显示 图片不可用 占位');
run(`imgFail(window.__qFail);`);
assert.equal(failed.src,imgNode.dataset.dead,'终态不再反复切换/闪烁');
console.log('PASS 临时URL失效 -> 本地缓存 -> 图片不可用占位，终态稳定不闪');

// 4) 引用内容变化才允许更新引用块
const changed={...imgReply,quoted:{...imgReply.quoted,text:'换了张图'}};
run(`renderedQuoteSig['MSG_IMG_QUOTE']='stale'`);
const updatedHtml=run(`renderMsg(${JSON.stringify(changed)})`);
assert.ok(updatedHtml.includes('换了张图'),'引用内容变化时重渲染得到新引用文本');
assert.notEqual(run(`renderedQuoteSig['MSG_IMG_QUOTE']`),'stale','引用内容变化时更新引用块指纹');
console.log('PASS 引用内容变化时增量更新');
console.log('QUOTE IMAGE UI CHECKS PASSED');
