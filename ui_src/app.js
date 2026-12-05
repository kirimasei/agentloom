'use strict';
let token=localStorage.getItem('agentloom_token')||'',me=localStorage.getItem('agentloom_sender')||'user',princ=null,ws=null,rt=null,hubcfg={};
let revWasActive=false;
let tab=localStorage.getItem('agentloom_tab')||'work',tmenuFor='';
const catOf=t=>(t&&t.category)||'work';
const TAB_NAMES={work:'工程',chore:'杂活',archived:'归档'};
let agents={},threads={},cur=null,msgs=[],apprs=[],closed=false,tinfo={},tset={},unread={},pendingNew=false,seq=0,hasMore=false,loadingOlder=false,fileCount=0;
let runs={},atts=[],newSettings={},acI=0,acMode='',issued=null,pvArt=null,editingMem=null,liveQueued=false,memCache=[],srT=null;
const openTools=new Set(),collapsedGroups=new Set(JSON.parse(localStorage.getItem('agentloom_groups')||'[]'));
const $=id=>document.getElementById(id);
const api=(p,o={})=>fetch(p,{...o,headers:{'X-Token':token,...(o.headers||{})}});
const jh={'Content-Type':'application/json'};
async function jfetch(p,o={}){const r=await api(p,o).catch(()=>null);if(!r)return{ok:false,status:0,data:null};let d=null;try{d=await r.json()}catch(e){}return{ok:r.ok,status:r.status,data:d}}
const errOf=r=>(r&&r.data&&(typeof r.data.detail==='string'?r.data.detail:JSON.stringify(r.data.detail||'')))||('HTTP '+(r?r.status:0));
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const esc=s=>escapeHtml(s==null?'':s);
const clip=(s,n)=>{s=String(s==null?'':s);return s.length>n?s.slice(0,n)+`\n…（共 ${s.length} 字符）`:s};
const hue=n=>{let h=0;for(const c of String(n))h=(h*31+c.charCodeAt(0))%360;return h};
const slot=n=>{const i=Object.keys(agents).sort().indexOf(n);return i<0?hue(n)%12:i};
function prof(n){const m=(agents[n]&&agents[n].meta)||{};const c=/^#[0-9a-f]{6}$/i.test(m.color||'')?m.color:`hsl(${slot(n)*137.508%360} 55% 50%)`;return{c,region:m.region||m.backend||'远端节点'}}
const getNodeProfile=n=>{const c=prof(n).c;return{color:c,bg:`color-mix(in srgb, ${c} 16%, transparent)`}};
const col=n=>agents[n]?prof(n).c:'var(--acc)';
const mono=n=>{const m=((agents[n]||{}).meta||{}).mono;return(m||String(n||'?').replace(/[^A-Za-z0-9]/g,'').slice(0,2)||'?').toUpperCase()};
const toast=t=>{const e=document.createElement('div');e.className='toast';e.textContent=t;$('toasts').append(e);setTimeout(()=>e.remove(),3200)};
const showToast=(k,t)=>toast(t);
const ago=s=>{if(!s)return'';const d=(Date.now()-new Date(s))/1000;return d<45?'刚刚':d<3600?`${~~(d/60)} 分钟前`:d<86400?`${~~(d/3600)} 小时前`:d<86400*7?`${~~(d/86400)} 天前`:new Date(s).toLocaleDateString('zh-CN')};
const clock=s=>new Date(s||Date.now()).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});
const fmt=n=>n<1024?n+' B':n<1048576?(n/1024).toFixed(1)+' KB':n<1073741824?(n/1048576).toFixed(1)+' MB':(n/1073741824).toFixed(2)+' GB';
const fmtSec=s=>s<60?`${Math.floor(s)} 秒`:s<3600?`${Math.floor(s/60)} 分 ${Math.floor(s%60)} 秒`:`${Math.floor(s/3600)} 小时 ${Math.floor(s%3600/60)} 分`;
const fmtN=n=>n>=1e6?(n/1e6).toFixed(1)+'M':n>=1e3?(n/1e3).toFixed(1)+'k':String(n);
const names=()=>Object.keys(agents).sort((a,b)=>(agents[b].online-agents[a].online)||a.localeCompare(b));
const mentionsOf=m=>(m.mentions&&m.mentions.length?m.mentions:[...String(m.content||'').matchAll(/@([\w-]+)/g)].map(x=>x[1])).filter(n=>agents[n]);
const capsOf=n=>((agents[n]||{}).meta||{}).adapter_caps||null;
const defsOf=n=>({...((capsOf(n)||{}).defaults||{}),...((agents[n]||{}).node_defaults||{})});
const modelLabel=(c,id)=>{const m=((c&&c.models)||[]).find(x=>x.id===id);return m?m.label:shortModel(id)};
const MODE_ICON={manual:'🔒',acceptEdits:'✎',plan:'📋',yolo:'⚡',auto:'🤖',dontAsk:'⛔'};
const YOLO_TEXT='全部放行：除硬禁止规则（读取凭据文件、删除系统根目录等破坏性命令）外，所有操作都会自动执行，不再弹审批卡；自动放行的高危操作会记录在回复下方的审计里。确定切换吗？';
const EFFORT={none:'关',minimal:'极低',low:'低',medium:'中',high:'高',xhigh:'超高',max:'最大',ultra:'极限'};
const effortLabel=e=>EFFORT[e]?`${EFFORT[e]}（${e}）`:e;
function effortsFor(c,m,dm){if(!c)return[];const id=m||dm||'';const item=(c.models||[]).find(x=>x.id===id);if(item&&Array.isArray(item.efforts))return item.efforts;return c.efforts||[]}
function modeLabel(c,id){const m=((c&&c.permission_modes)||[]).find(x=>x.id===id);return m?m.label:id}
const shortModel=m=>String(m||'').replace(/^claude-/,'').replace(/-\d{8}$/,'');
const canControl=()=>!!(princ&&princ.can_control);
const canDecide=a=>!!princ&&(princ.can_control||(princ.allowed_agents||[]).includes('*')||(princ.allowed_agents||[]).includes(a.target_agent));
const isMobile=()=>window.matchMedia&&window.matchMedia('(max-width:820px)').matches;

/* ── tools ── */
function parseInput(x){if(x==null)return{};if(typeof x==='string'){try{const v=JSON.parse(x);return v&&typeof v==='object'?v:{_raw:x}}catch(e){return{_raw:x}}}if(x._truncated)return{_raw:x._truncated};return x}
const toolLabel=n=>{n=String(n||'');const m=n.match(/^mcp__(.+?)__(.+)$/);return m?`${m[2]} · ${m[1]}`:n||'工具'};
function toolSummary(name,i){const n=String(name||'');if(i._raw)return i._raw.slice(0,240);
 if(n==='Bash'||n==='PowerShell')return i.command||'';if(i.file_path)return i.file_path;if(i.notebook_path)return i.notebook_path;
 if(n==='Glob'||n==='Grep')return(i.pattern||'')+(i.path?'  ·  '+i.path:'');if(i.url)return i.url;if(i.query)return i.query;
 if(n==='TodoWrite'&&Array.isArray(i.todos))return i.todos.length+' 项';if(i.description)return i.description;if(i.prompt)return i.prompt;
 const v=Object.values(i).find(v=>typeof v==='string');return v||''}
function lineDiff(a,b){const A=String(a??'').split('\n'),B=String(b??'').split('\n'),n=A.length,m=B.length;
 if(n*m>90000)return[...A.map(l=>['d',l]),...B.map(l=>['a',l])];
 const dp=Array.from({length:n+1},()=>new Uint16Array(m+1));
 for(let i=n-1;i>=0;i--)for(let j=m-1;j>=0;j--)dp[i][j]=A[i]===B[j]?dp[i+1][j+1]+1:Math.max(dp[i+1][j],dp[i][j+1]);
 const out=[];let i=0,j=0;while(i<n&&j<m){if(A[i]===B[j]){out.push(['c',A[i]]);i++;j++}else if(dp[i+1][j]>=dp[i][j+1])out.push(['d',A[i++]]);else out.push(['a',B[j++]])}
 while(i<n)out.push(['d',A[i++]]);while(j<m)out.push(['a',B[j++]]);return out}
function diffBlock(lines){const keep=new Array(lines.length).fill(false);lines.forEach((l,i)=>{if(l[0]!=='c')for(let k=Math.max(0,i-3);k<=Math.min(lines.length-1,i+3);k++)keep[k]=true});
 let h='',skipped=0;lines.slice(0,4000).forEach((l,i)=>{if(!keep[i]){skipped++;return}if(skipped){h+=`<div class="h">⋯ ${skipped} 行未改动</div>`;skipped=0}h+=`<div class="${l[0]}">${l[0]==='a'?'+':l[0]==='d'?'-':' '} ${esc(l[1])}</div>`});
 if(skipped)h+=`<div class="h">⋯ ${skipped} 行未改动</div>`;return`<div class="diff">${h}</div>`}
const isEditTool=n=>n==='Edit'||n==='MultiEdit'||n==='Write'||n==='ApplyPatch';
function patchLines(changes){const out=[];(changes||[]).forEach(c=>{out.push(['h',c.path||'']);const kind=c.kind||'update';
 for(const l of String(c.diff??'').split('\n')){if(l.startsWith('+++')||l.startsWith('---')||l.startsWith('\\'))continue;
  if(l.startsWith('@@'))out.push(['h',l]);else if(l.startsWith('+'))out.push(['a',l.slice(1)]);else if(l.startsWith('-'))out.push(['d',l.slice(1)]);
  else if(l.startsWith(' '))out.push(['c',l.slice(1)]);else if(l)out.push([kind==='add'?'a':kind==='delete'?'d':'c',l])}});return out}
function editDiff(n,i){let lines=[];if(n==='Edit')lines=lineDiff(i.old_string,i.new_string);else if(n==='MultiEdit'&&Array.isArray(i.edits))i.edits.forEach((e,k)=>{if(k)lines.push(['h','']);lines=lines.concat(lineDiff(e.old_string,e.new_string))});else if(n==='Write')lines=String(i.content??'').split('\n').map(l=>['a',l]);else if(n==='ApplyPatch'&&Array.isArray(i.changes))lines=patchLines(i.changes);
 const a=lines.filter(l=>l[0]==='a').length,d=lines.filter(l=>l[0]==='d').length;return{lines,a,d}}
function diffHtml(a,b){return diffBlock(lineDiff(a,b))}
function todoList(todos){return`<ul class="todo">${todos.map(t=>`<li class="${esc(t.status||'')}"><span>${t.status==='completed'?'☑':t.status==='in_progress'?'◐':'☐'}</span><span>${esc(t.status==='in_progress'&&t.activeForm?t.activeForm:t.content||'')}</span></li>`).join('')}</ul>`}
function toolDetail(name,i){const n=String(name||'');if(i._raw)return`<pre>${esc(clip(i._raw,4000))}</pre>`;
 if(n==='Bash'||n==='PowerShell')return`<pre>$ ${esc(i.command||'')}</pre>${i.description?`<div class="note">${esc(i.description)}</div>`:''}`;
 if(isEditTool(n))return diffBlock(editDiff(n,i).lines);
 if(n==='TodoWrite'&&Array.isArray(i.todos))return todoList(i.todos);
 if(n==='Read'||n==='Glob'||n==='Grep'||n==='WebSearch'||n==='WebFetch')return'';
 return`<pre>${esc(clip(JSON.stringify(i,null,2),4000))}</pre>`}
function toolCard(x){const inp=parseInput(x.input),n=String(x.name||''),st=x.status||'done',k=x.id||'';
 if(n==='TodoWrite'&&Array.isArray(inp.todos))return`<div class="tr ${st}"><summary style="display:flex;gap:8px;align-items:center;list-style:none"><span class="dt"></span><b>更新待办</b></summary>${todoList(inp.todos)}</div>`;
 let extra='';if(isEditTool(n)){const d=editDiff(n,inp);extra=`<span class="cnt"><span class="a">+${d.a}</span> <span class="d">−${d.d}</span></span>`}
 const out=x.output?`<div class="lbl">${st==='error'?'错误':'结果'}</div><pre>${esc(clip(x.output,6000))}</pre>`:'';
 return`<details class="tr ${st}${x.parent?' sub':''}" data-k="${esc(k)}"${openTools.has(k)?' open':''}><summary><span class="dt"></span><b>${esc(toolLabel(n))}</b><code>${esc(toolSummary(n,inp))}</code>${extra}<span class="chev">▾</span></summary><div class="tb">${toolDetail(n,inp)}${out}</div></details>`}

/* ── messages ── */
const dur=ms=>ms<1000?ms+' ms':fmtSec(ms/1000);
function auditBlock(x){const a=Array.isArray(x.audit)?x.audit:[];if(!a.length)return'';
 return`<details class="audit"><summary>🛡 全部放行模式自动批准了 ${a.length} 项高危操作</summary><ul>${a.map(i=>`<li><b>${esc(toolLabel(i.tool||''))}</b> <code>${esc(i.summary||'')}</code><small> — ${esc(i.reason||'')}</small></li>`).join('')}</ul></details>`}
function metaLine(x){if(!x||typeof x!=='object')return'';const p=[];
 if(x.model)p.push(esc(shortModel(x.model)));if(x.effort)p.push(esc(x.effort));if(x.duration_ms)p.push(dur(x.duration_ms));
 const u=x.usage||{};if(u.output_tokens)p.push(fmtN(u.output_tokens)+' tok');if(typeof x.cost_usd==='number')p.push('$'+x.cost_usd.toFixed(x.cost_usd<.1?4:2));
 if(x.unsolicited)p.push('后台任务');if(x.interrupted)p.push('<span class="err">已中断</span>');else if(x.ok===false)p.push('<span class="err">出错</span>');
 return(p.length?`<div class="mf">${p.join(' · ')}</div>`:'')+auditBlock(x)}
const mediaCache=new Map(),mediaMetaCache=new Map();
function mediaKind(ct,fn){const t=String(ct||'').split(';')[0].toLowerCase(),n=String(fn||'').toLowerCase();
 if(/^image\/(png|jpe?g|gif|webp|bmp|svg)/.test(t)||/\.(png|jpe?g|gif|webp|bmp)$/.test(n))return'image';
 if(/^video\/(mp4|webm|quicktime)/.test(t)||/\.(mp4|webm|mov)$/.test(n))return'video';
 if(/^audio\/(mpeg|wav|ogg|mp4|webm)/.test(t)||/\.(mp3|wav|ogg|m4a)$/.test(n))return'audio';
 return''}
function artMetaOf(id){const list=(tinfo&&tinfo.artifacts)||[];return list.find(a=>a&&a.id===id)||mediaMetaCache.get(id)||null}
function inlineMediaHtml(content){const ids=[...new Set([...String(content||'').matchAll(/\bart_[0-9]+_[a-f0-9]+\b/g)].map(x=>x[0]))];
 if(!ids.length)return'';const cards=[];
 for(const id of ids){const a=artMetaOf(id),k=a?mediaKind(a.content_type,a.filename):'unknown';
  if(a&&!k)continue;
  const cached=mediaCache.get(id),fn=a?a.filename:id;
  const inner=cached&&k?mediaInnerHtml(id,k,cached,fn):`<div class="note" style="padding:10px 12px">正在加载预览…</div>`;
  cards.push(`<div class="mmedia" data-mart="${esc(id)}" data-mkind="${esc(k)}" data-mname="${esc(fn)}">${inner}</div>`)}
 return cards.length?`<div class="mmedia-list">${cards.join('')}</div>`:''}
function mediaInnerHtml(id,k,url,fn){const body=k==='image'?`<img src="${url}" alt="${esc(fn)}" data-pv="${esc(id)}">`:k==='video'?`<video src="${url}" controls playsinline preload="metadata"></video>`:`<audio src="${url}" controls></audio>`;
 return`${body}<div class="mmcap"><span title="${esc(fn)}">${esc(fn)}</span><button type="button" class="btn sm" data-f="${esc(id)}" data-fn="${esc(fn)}">下载</button></div>`}
async function hydrateMedia(){const nodes=document.querySelectorAll('#feed .mmedia[data-mart]');
 for(const el of nodes){const id=el.dataset.mart;if(!id||el.dataset.hydrated==='1')continue;el.dataset.hydrated='1';
  let a=artMetaOf(id);
  if(!a){const r0=await jfetch('/api/artifacts/'+encodeURIComponent(id));if(r0.ok&&r0.data){a=r0.data;mediaMetaCache.set(id,a)}}
  if(!a){el.remove();continue}
  const k=mediaKind(a.content_type,a.filename);if(!k){el.remove();continue}
  if(a.size_bytes>200*1024*1024){el.innerHTML=`<div class="mmcap"><span>${esc(a.filename)}（文件过大，请下载）</span><button type="button" class="btn sm" data-f="${esc(id)}" data-fn="${esc(a.filename)}">下载</button></div>`;continue}
  let url=mediaCache.get(id);
  if(!url){const r=await api(`/api/artifacts/${encodeURIComponent(id)}/download?inline=1`).catch(()=>null);if(!r||!r.ok){el.innerHTML=`<div class="mmcap"><span>${esc(a.filename)}（加载失败）</span><button type="button" class="btn sm" data-f="${esc(id)}" data-fn="${esc(a.filename)}">下载</button></div>`;continue}
   url=URL.createObjectURL(await r.blob());mediaCache.set(id,url)}
  el.innerHTML=mediaInnerHtml(id,k,url,a.filename)}}
function asstBody(m){const x=m.meta||{},tl=Array.isArray(x.timeline)?x.timeline:[];let lastText=-1;tl.forEach((t,i)=>{if(t.type==='text')lastText=i});
 const parts=tl.map((t,i)=>t.type==='tool'?toolCard({id:'h'+m.id+'_'+t.id,name:t.name,input:t.input,output:t.output,status:t.ok===false?'error':'done',parent:t.parent}):t.type==='text'&&i!==lastText?`<div class="md">${formatContent(t.text||'')}</div>`:'');
 parts.push(`<div class="md">${formatContent(m.content||'')}</div>`);
 const mm=inlineMediaHtml(m.content||'');if(mm)parts.push(mm);
 return parts.join('')}
function asstHead(n,extra){return`<div class="hd" style="--c:${col(n)}"><span class="av">${esc(mono(n))}</span><b>${esc(n)}</b>${extra||''}</div>`}
function rowMsg(m,p,i){const s=m.sender||'unknown';
 if(m.role==='system'||s==='system')return`<div class="sys">${esc(m.content||'')}</div>`;
 if(m.role==='agent'||agents[s]&&m.role!=='human')return`<div class="msg asst" data-i="${i}">${asstHead(s,`<span>${clock(m.timestamp)}</span><span class="acts"><button type="button" class="cp">复制</button></span>`)}${asstBody(m)}${metaLine(m.meta)}</div>`;
 return`<div class="msg user" data-i="${i}"><div>${s!==me?`<div class="who">${esc(s)}</div>`:''}<div class="bub md">${formatContent(m.content||'')}</div>${inlineMediaHtml(m.content||'')}</div></div>`}

/* ── approvals ── */
function aprCard(a,inline){const p=a.payload||{},opts=p.options||['allow_once','deny'],isTool=p.kind==='tool';
 const inp=parseInput(p.input||{}),n=p.tool_name||'';
 const verb={Bash:'运行命令',PowerShell:'运行命令',Edit:'修改文件',MultiEdit:'修改文件',Write:'写入文件',Read:'读取文件',WebFetch:'访问网页',WebSearch:'搜索网络',Glob:'查找文件',Grep:'搜索内容'}[n]||('使用 '+toolLabel(n));
 const title=isTool?`${esc(a.target_agent)} 想要${verb}`:esc(a.summary||a.action);
 let detail='';if(isTool){if(n==='Bash'||n==='PowerShell')detail=`<pre class="pre">$ ${esc(clip(inp.command||'',3000))}</pre>`;else if(isEditTool(n))detail=`<div class="note">${esc(inp.file_path||'')}</div>${diffBlock(editDiff(n,inp).lines)}`;else detail=`<pre class="pre">${esc(clip(toolSummary(n,inp),1200))}</pre>`}
 else detail=`<div class="note">${esc(a.requester)} 请求执行 ${esc(a.action)}</div>`;
 const always=(n==='Bash'||n==='PowerShell')?'总是允许这条命令':(inp.file_path||inp.notebook_path||inp.path)?'总是允许此文件':inp.url?'总是允许此网址':'总是允许此工具';
 const lbl={allow_once:'允许',allow_always:always,deny:'拒绝'},key={allow_once:'1',allow_always:'2',deny:'3'};
 const btns=canDecide(a)?opts.map(o=>`<button type="button" class="btn sm${o==='allow_once'?' pri':o==='deny'?' no':''}" data-d="${o}" data-id="${esc(a.id)}">${lbl[o]||esc(o)}${inline?`<kbd>${key[o]||''}</kbd>`:''}</button>`).join(''):'<span class="note">等待有权限的人审批</span>';
 const g=(a.thread_id===cur?tinfo:(threads[a.thread_id]||{})).agent_approvals,hi=!!(p.reason||p.kind==='pattern'||p.risk==='high');
 const rv=g&&g.active?`<div class="note">${hi?'⚠ 高危操作，智能体互审不适用，需要人来决定':`🤖 已开启互审：${esc((g.approvers||[]).filter(x=>x!==a.target_agent&&x!==a.requester).join('、')||'无可用审查者')} 可以代为审批`}</div>`:'';
 const where=!inline&&a.thread_id&&a.thread_id!==cur?`<div class="where">对话：${esc((threads[a.thread_id]||{}).topic||a.thread_id)} · <button type="button" class="more" data-goto="${esc(a.thread_id)}">前往</button></div>`:'';
 return`<div class="apr"><div class="at">${title}${p.description&&isTool?` <small>· ${esc(p.description)}</small>`:''}</div>${p.reason?`<div class="why">⚠ ${esc(p.reason)}</div>`:''}${detail}${rv}<div class="ab">${btns}</div>${where}</div>`}
function renderDec(){const live=new Set(names().filter(liveFor));
 $('dec').innerHTML=apprs.filter(a=>a.status==='pending'&&!(a.thread_id===cur&&live.has(a.target_agent))).slice(0,3).map(a=>aprCard(a,false)).join('')}

/* ── live runs ── */
function runFor(agent,tid,rid){let r=runs[agent];if(!r||r.thread_id!==tid||(rid&&r.run_id&&r.run_id!==rid)){r=runs[agent]={agent,thread_id:tid,run_id:rid||'',items:[],started:Date.now()}}if(rid&&!r.run_id)r.run_id=rid;return r}
const findTool=(r,id)=>r.items.find(x=>x.t==='tool'&&x.id===id);
function applyEvent(agent,tid,rid,ev){const r=runFor(agent,tid,rid),it=r.items,last=it[it.length-1];
 switch(ev.kind){
  case'text':if(last&&last.t==='text')last.v+=ev.delta||'';else it.push({t:'text',v:ev.delta||''});break;
  case'thinking_start':it.push({t:'think',v:'',k:'th_'+rid+'_'+it.length,s:Date.now()});break;
  case'thinking':if(last&&last.t==='think')last.v+=ev.delta||'';else it.push({t:'think',v:ev.delta||'',k:'th_'+rid+'_'+it.length,s:Date.now()});break;
  case'tool_pending':if(!findTool(r,ev.id))it.push({t:'tool',id:ev.id,name:ev.name,status:'pending'});break;
  case'tool_start':{let x=findTool(r,ev.id);if(!x){x={t:'tool',id:ev.id};it.push(x)}Object.assign(x,{name:ev.name||x.name,input:ev.input,status:'running',parent:ev.parent});break}
  case'tool_end':{let x=findTool(r,ev.id);if(!x){x={t:'tool',id:ev.id,name:ev.name};it.push(x)}x.status=ev.is_error?'error':'done';x.output=ev.output;break}
  case'notice':it.push({t:'note',v:ev.text||''});break;
  case'session':r.session=ev;break;
  case'result':r.done=true;break}
 for(const x of it)if(x.t==='think'&&x!==it[it.length-1]&&!x.e)x.e=Date.now();
 if(it.length>600)it.splice(0,it.length-600);
 if(tid===cur)scheduleLive()}
function liveFor(n){const a=agents[n];const w=a&&a.online?a.working:null;const r=runs[n];return!!cur&&((w&&w.thread_id===cur)||(r&&r.thread_id===cur&&!r.finished))}
function itemHtml(x,i,r){if(x.t==='tool'&&x.name==='TodoWrite'&&!r.done)return`<div class="tr done"><summary style="display:flex;gap:8px;align-items:center;list-style:none"><span class="dt"></span><b>更新待办</b><code>见输入框上方</code></summary></div>`;if(x.t==='text')return`<div class="md${i===r.items.length-1&&!r.done?' cursor':''}">${formatContent(x.v)}</div>`;
 if(x.t==='think'){const secs=Math.max(1,Math.round(((x.e||Date.now())-x.s)/1000));return`<details class="think" data-k="${esc(x.k)}"${openTools.has(x.k)?' open':''}><summary>✻ ${x.e?`思考了 ${secs} 秒`:'思考中…'}</summary><pre>${esc(x.v)}</pre></details>`}
 if(x.t==='tool')return toolCard(x);if(x.t==='note')return`<div class="note">${esc(x.v)}</div>`;return''}
function liveState(n){const a=agents[n]||{},w=(a.online&&a.working)||{},r=runs[n]&&runs[n].thread_id===cur?runs[n]:null;
 const pend=apprs.filter(p=>p.status==='pending'&&p.thread_id===cur&&p.target_agent===n);
 const running=r&&[...r.items].reverse().find(x=>x.t==='tool'&&(x.status==='running'||x.status==='pending'));
 const thinking=r&&r.items.length&&r.items[r.items.length-1].t==='think';
 const act=w.state==='queued'?'排队中':pend.length?'等待你的审批':running?`正在运行 ${toolLabel(running.name)}`:thinking?'正在思考':(w.tool&&w.tool.name?`正在运行 ${toolLabel(w.tool.name)}`:r&&r.items.length?'正在输出':'正在思考');
 const started=Date.parse(w.started_at||'')||(r?r.started:Date.now());
 return{a,w,r,pend,act,el:Math.max(0,(Date.now()-started)/1000)}}
function liveCard(n){const s=liveState(n);
 const body=s.r?s.r.items.map((x,i)=>itemHtml(x,i,s.r)).join(''):(s.w.preview?`<div class="md cursor">${formatContent(s.w.preview)}</div>`:'<div class="md cursor"></div>');
 return`<div class="msg asst live" data-agent="${esc(n)}">${asstHead(n,`<span>${esc(s.act)}</span>`)}${body}${s.pend.map(p=>aprCard(p,true)).join('')}</div>`}
function scheduleLive(){if(liveQueued)return;liveQueued=true;requestAnimationFrame(()=>{liveQueued=false;renderLive()})}
function renderLive(){const f=$('feed'),c=f.querySelector('.col');if(!c){renderDock();return}const near=f.scrollHeight-f.scrollTop-f.clientHeight<200;
 c.querySelectorAll('.live').forEach(e=>e.remove());if(cur)names().filter(liveFor).forEach(n=>c.insertAdjacentHTML('beforeend',liveCard(n)));
 if(near)f.scrollTop=f.scrollHeight;renderDock()}
setInterval(()=>{if(cur&&names().some(liveFor))scheduleLive()},1000);

/* ── sidebar ── */
const plain=t=>String(t||'').replace(/```[\s\S]*?```/g,'[代码]').replace(/[`*#>_]/g,'').replace(/\s+/g,' ').trim();
function renderSide(){const q=$('ts').value.trim().toLowerCase();
 const all=Object.values(threads);
 $('tabs').innerHTML=['work','chore','archived'].map(k=>{const n=all.filter(t=>catOf(t)===k&&unread[t.id]).length;return`<button type="button" data-tab="${k}" class="${tab===k?'on':''}">${TAB_NAMES[k]}${n?`<small>${n}</small>`:''}</button>`}).join('');
 const l=all.sort((a,b)=>(!!b.pinned-!!a.pinned)||(b.last_activity||'').localeCompare(a.last_activity||'')).filter(t=>q?`${t.topic||''} ${t.project||''} ${(t.participants||[]).join(' ')} ${(t.last_message&&t.last_message.preview)||''}`.toLowerCase().includes(q):(catOf(t)===tab||t.id===cur));
 const groups=new Map();for(const t of l){const g=t.project||'';if(!groups.has(g))groups.set(g,[]);groups.get(g).push(t)}
 const keys=[...groups.keys()].sort((a,b)=>(a===''?1:0)-(b===''?1:0)||(groups.get(b)[0].last_activity||'').localeCompare(groups.get(a)[0].last_activity||''));
 const row=t=>{const w=Object.values(agents).some(a=>a.online&&a.working&&a.working.thread_id===t.id),ap=apprs.some(a=>a.status==='pending'&&a.thread_id===t.id),u=unread[t.id];
  return`<button type="button" class="ti ${t.id===cur?'on':''}" data-t="${esc(t.id)}" title="${esc(t.topic||t.id)}">${ap?'<span class="st ap" title="待审批"></span>':w?'<span class="st run" title="运行中"></span>':u?'<span class="st un" title="有新消息"></span>':''}<b>${t.pinned?'📌 ':''}${esc(t.topic||t.id)}</b>${q&&catOf(t)!==tab?`<small class="cat">${TAB_NAMES[catOf(t)]}</small>`:''}<em>${t.is_closed?'已关闭':ago(t.last_activity)}</em></button>`};
 $('tl').innerHTML=keys.map(g=>{const items=groups.get(g),open=!collapsedGroups.has(g);if(keys.length===1&&g==='')return items.map(row).join('');
  return`<div class="grp"><button type="button" class="gh" data-grp="${esc(g)}">${open?'▾':'▸'} ${esc(g||'未归类')}<small>${items.length}</small></button>${open?items.map(row).join(''):''}</div>`}).join('')||`<p class="hint" style="padding:8px 12px">${q?'没有匹配的对话':'这里还没有对话'}</p>`;
 $('tk').hidden=!canControl();$('nodes').hidden=!canControl();$('who').textContent='☺ '+me;renderQuota();
 $('agents').innerHTML=names().map(n=>{const a=agents[n],u=usageText(a);return`<button type="button" class="ag ${a.online?'':'off'}" data-n="${esc(n)}" style="--c:${col(n)}" title="${esc(prof(n).region)}${u?' · 额度 '+esc(u):''}${canControl()?' · 右键编辑标签，Shift+点击重启':''}"><i></i>${esc(n)}${u?` <small>${esc(u)}</small>`:''}</button>`}).join('');
 const on=names().filter(n=>agents[n].online).length;$('conn').textContent=ws&&ws.readyState===1?'':(ws&&ws.readyState===0?'连接中…':'重连中…');
 document.title=(cur?($('title').textContent+' · '):'')+'AgentLoom'+(on?'':' (无节点在线)')}
function resetIn(v){if(v==null||v==='')return'';let ms=typeof v==='number'?(v<1e12?v*1000:v):Date.parse(v);if(!ms||isNaN(ms))return'';let s=Math.max(0,Math.round((ms-Date.now())/1000));
 const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return(d?`${d}天${h}小时`:h?`${h}小时${m}分`:`${m}分`)+'后重置'}
function quotaAgent(){const withU=names().filter(n=>{const w=((agents[n]||{}).usage||{}).windows;return w&&(w.five_hour||w.seven_day)});const pref=localStorage.getItem('agentloom_quota_agent');
 return withU.includes(pref)?pref:(withU.find(n=>agents[n].online)||withU[0]||'')}
function renderQuota(){const el=$('quota');if(!el)return;const n=quotaAgent(),show=localStorage.getItem('agentloom_quota_show')!=='0';$('qtog').textContent=show?'▤ 隐藏额度条':'▤ 显示额度条';$('qtog').hidden=!n;
 if(!n||!show){el.hidden=true;return}const u=agents[n].usage||{},w=u.windows||{};
 const bar=(label,x)=>{if(!x||x.utilization==null)return'';const p=Math.max(0,Math.min(100,Math.round(x.utilization*100)));const lv=p>=90?'hi':p>=70?'mid':'ok';
  return`<div class="qb"><span>${label}</span><i class="${lv}"><b style="width:${p}%"></b></i><em>${p}%${x.resets_at?' · '+resetIn(x.resets_at):''}</em></div>`};
 el.hidden=false;el.innerHTML=`<div class="qh"><button type="button" class="qn" data-qnext title="切换要显示的节点">额度 · ${esc(n)}</button><small>${u.updated?'更新于 '+ago(u.updated):''}</small></div>${bar('5 小时',w.five_hour)}${bar('本周',w.seven_day)}`}
function usageText(a){const w=a&&a.usage&&a.usage.windows;if(!w)return'';const p=[];if(w.five_hour&&w.five_hour.utilization!=null)p.push('5h '+Math.round(w.five_hour.utilization*100)+'%');if(w.seven_day&&w.seven_day.utilization!=null)p.push('7d '+Math.round(w.seven_day.utilization*100)+'%');return p.join(' · ')}

/* ── header / feed ── */
function head(){$('app').classList.toggle('home',!cur);$('wsb').hidden=!cur||!fsAgents().length;['setb','cls','del'].forEach(id=>$(id).hidden=!cur);$('cls').textContent=closed?'重开':'关闭';$('filb').textContent=fileCount?`文件 ${fileCount}`:'文件';
 $('title').textContent=cur?(tinfo.topic||(threads[cur]||{}).topic||'对话'):'新对话';
 const c=tinfo.message_count!=null?tinfo.message_count:msgs.length;$('sub').textContent=cur?[`${c} 条消息`,tinfo.project?`项目 ${tinfo.project}`:'',tinfo.max_rounds?`第 ${tinfo.round_count}/${tinfo.max_rounds} 轮`:'',(tinfo.agent_approvals&&tinfo.agent_approvals.active)?`🤖 互审中（${tinfo.agent_approvals.used}/${tinfo.agent_approvals.max_decisions}）`:'',usageLine(tinfo.usage)].filter(Boolean).join(' · '):'';
 const us=tinfo.usage||{};$('sub').title=us.turns?`输入 ${fmtN(us.input_tokens||0)} · 输出 ${fmtN(us.output_tokens||0)} · 缓存读 ${fmtN(us.cache_read_input_tokens||0)} · 缓存写 ${fmtN(us.cache_creation_input_tokens||0)} tok · ${us.turns} 轮`+Object.entries(us.by_agent||{}).map(([k,v])=>`\n${k}: ${fmtN((v.input_tokens||0)+(v.output_tokens||0))} tok${typeof v.cost_usd==='number'?' · $'+v.cost_usd.toFixed(2):''}`).join(''):'';
 $('in').disabled=!!(cur&&closed);renderPills();renderSide()}
function render(){head();renderDec();renderFeed()}
function usageLine(u){if(!u||!u.turns)return'';const tok=(u.input_tokens||0)+(u.output_tokens||0)+(u.cache_read_input_tokens||0)+(u.cache_creation_input_tokens||0);
 return`本会话 ${fmtN(tok)} tok`+(typeof u.cost_usd==='number'&&u.cost_usd>0?` · $${u.cost_usd.toFixed(u.cost_usd<.1?3:2)}`:'')}
async function patchThread(id,body,msg){const r=await jfetch('/api/threads/'+encodeURIComponent(id),{method:'PATCH',headers:jh,body:JSON.stringify(body)});if(r.ok){threads[id]={...(threads[id]||{}),...r.data.thread};if(id===cur)tinfo={...tinfo,...r.data.thread};renderSide();head();if(msg)toast(msg)}else toast('操作失败：'+errOf(r))}
function openTmenu(id,x,y){tmenuFor=id;const t=threads[id]||{},m=$('tmenu'),c=catOf(t);
 m.innerHTML=`<button type="button" data-tm="pin">${t.pinned?'取消置顶':'📌 置顶'}</button>${c!=='work'?'<button type="button" data-tm="work">移到「工程」</button>':''}${c!=='chore'?'<button type="button" data-tm="chore">移到「杂活」</button>':''}${c!=='archived'?'<button type="button" data-tm="archived">归档</button>':''}<button type="button" data-tm="rename">重命名</button>`;
 m.hidden=false;m.style.left=Math.min(x,innerWidth-180)+'px';m.style.top=Math.min(y,innerHeight-200)+'px'}
function tmenuAct(a){const id=tmenuFor;$('tmenu').hidden=true;if(!id)return;const t=threads[id]||{};
 if(a==='pin')return patchThread(id,{pinned:!t.pinned},t.pinned?'已取消置顶':'已置顶');
 if(a==='rename'){const v=(prompt('对话名称',t.topic||'')||'').trim();if(v)patchThread(id,{topic:v},'已重命名');return}
 patchThread(id,{category:a},'已移到「'+TAB_NAMES[a]+'」')}
function heroHtml(){const on=names().filter(n=>agents[n].online),h=new Date().getHours(),g=h<6?'夜深了':h<12?'早上好':h<18?'下午好':'晚上好';
 const sug=[['检查服务器状态','请检查当前服务器的资源占用、运行中的服务和最近的错误日志。'],['解释一个项目','帮我梳理当前工作目录里的项目结构，说明各部分的作用。'],['写一个脚本','帮我写一个脚本：'],['排查一个问题','帮我排查这个问题：']];
 if(!names().length)return`<div class="hero"><h1><i>✻</i> ${g}，${esc(me)}</h1><p>还没有节点接入。先签发 worker 凭证，再在目标主机运行 <code class="inline-code">agentloom worker --adapter claude</code>。</p>${canControl()?'<div class="sugg"><button type="button" data-opentk>签发凭证</button></div>':''}</div>`;
 return`<div class="hero"><h1><i>✻</i> ${g}，${esc(me)}</h1><p>${on.length?`${on.length} 个节点在线 · 默认发给 ${esc(tgtAgent()||on[0])}`:'当前没有节点在线'}</p><div class="sugg">${sug.map(s=>`<button type="button" data-q="${esc(s[1])}">${esc(s[0])}</button>`).join('')}</div></div>`}
function renderFeed(force){const f=$('feed');
 if(!cur){f.innerHTML=heroHtml();renderDock();return}
 const near=f.scrollHeight-f.scrollTop-f.clientHeight<120;
 f.innerHTML=`<div class="col">${hasMore?'<p class="note" style="text-align:center">向上滚动加载更早的消息</p>':''}${msgs.map((m,i)=>rowMsg(m,msgs[i-1],i)).join('')}</div>`;
 hydrateMedia();renderLive();if(force||near){f.scrollTop=f.scrollHeight;$('jump').hidden=true}else $('jump').hidden=false}
async function loadOlder(){if(!cur||!hasMore||loadingOlder||!msgs.length)return;loadingOlder=true;const f=$('feed'),h0=f.scrollHeight,my=seq;
 const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}?limit=100&before=${encodeURIComponent(msgs[0].id)}`);
 if(my===seq&&r.ok){msgs=[...(r.data.messages||[]),...msgs];hasMore=!!r.data.has_more;renderFeed();f.scrollTop=f.scrollHeight-h0}loadingOlder=false}
async function select(id){const my=++seq;cur=id;unread[id]=0;pendingNew=false;msgs=[];tinfo=threads[id]||{};tset={};hasMore=false;$('app').classList.remove('open');head();$('feed').innerHTML='<div class="col"><p class="note" style="text-align:center;margin-top:30px">加载中…</p></div>';
 const r=await jfetch('/api/threads/'+encodeURIComponent(id)+'?limit=150');if(my!==seq)return;if(!r.ok){toast('加载对话失败：'+errOf(r));return}const d=r.data;
 msgs=d.messages||[];hasMore=!!d.has_more;tinfo=d;tset=d.settings||{};fileCount=(d.artifacts||[]).length;closed=!!d.is_closed;$('tgt').dataset.ready='';$('tgt').dataset.user='';head();renderDec();renderFeed(true);if(!$('wsp').hidden){wsState.path='';wsState.file=null;openWs()}if(!isMobile())$('in').focus()}
function home(){$('wsp').hidden=true;cur=null;msgs=[];tinfo={};tset={};fileCount=0;closed=false;hasMore=false;seq++;$('app').classList.remove('open');$('tgt').dataset.ready='';$('tgt').dataset.user='';head();renderDec();renderFeed();if(!isMobile())$('in').focus()}

/* ── composer ── */
function defaultTarget(){if(cur){const saved=localStorage.getItem('agentloom_tgt_'+cur);if(saved&&agents[saved])return saved;for(let i=msgs.length-1;i>=0;i--){if(agents[msgs[i].sender])return msgs[i].sender}
  const p=(threads[cur]||{}).participants||[];const a=p.find(x=>agents[x]);if(a)return a}
 const g=localStorage.getItem('agentloom_tgt');if(g&&agents[g])return g;const on=names().filter(n=>agents[n].online);return on.find(capsOf)||on[0]||''}
const tgtAgent=()=>$('tgt').value;
const curSettings=n=>(cur?tset[n]:newSettings[n])||{};
function renderPills(){const s=$('tgt'),list=names(),v=s.dataset.ready&&(s.value||s.dataset.user)?s.value:defaultTarget();
 s.innerHTML=`<option value="">@ 指定</option>`+list.map(n=>`<option value="${esc(n)}">${agents[n].online?'●':'○'} ${esc(n)}</option>`).join('');s.value=list.includes(v)?v:'';s.dataset.ready='1';
 const n=s.value,c=capsOf(n),cs=curSettings(n),d=defsOf(n);
 const opt=o=>`<option value="${esc(o.id)}"${o.desc?` title="${esc(o.desc)}"`:''}>${esc(o.label)}</option>`;
 const fill=(id,opts,val,tip)=>{const el=$(id);el.hidden=!c;if(!c)return;const main=opts.filter(o=>!o.advanced),adv=opts.filter(o=>o.advanced);
  el.innerHTML=main.map(opt).join('')+(adv.length?`<optgroup label="高级">${adv.map(opt).join('')}</optgroup>`:'');el.value=opts.some(o=>o.id===val)?val:'';
  const sel=opts.find(o=>o.id===el.value);el.title=tip+(sel&&sel.desc?'：'+sel.desc:'')};
 const hasModels=!!(c&&((c.models||[]).some(m=>m.id)||cs.model||d.model));
 const effs=effortsFor(c,cs.model,d.model);
 const hasEfforts=effs.length>0;
 const hasModes=!!(c&&(c.permission_modes||[]).length);
 if(hasModels){const models=[{id:'',label:'默认 · '+(d.model?modelLabel(c,d.model):'自动'),desc:'使用节点默认模型'},...(c.models||[]).filter(m=>m.id)];if(cs.model&&!models.some(m=>m.id===cs.model))models.push({id:cs.model,label:shortModel(cs.model)});
  fill('pm',models,cs.model||'','模型')}else $('pm').hidden=true;
 if(hasEfforts){fill('pe',[{id:'',label:'强度 · 默认'+(d.effort&&effs.includes(d.effort)?`（${EFFORT[d.effort]||d.effort}）`:'')},...effs.map(e=>({id:e,label:'强度 · '+(EFFORT[e]||e)}))],effs.includes(cs.effort)?cs.effort:'','推理强度')}else $('pe').hidden=true;
 if(hasModes){const dm=d.permission_mode||'manual';
  fill('pp',[{id:'',label:`${MODE_ICON[dm]||''} 默认 · ${modeLabel(c,dm)}`,desc:'使用节点默认权限模式'},...(c.permission_modes||[]).map(m=>({...m,label:`${MODE_ICON[m.id]||''} ${m.label}`}))],cs.permission_mode||'','权限模式（Shift+Tab 切换）')}else $('pp').hidden=true;
 $('in').placeholder=cur&&closed?'对话已关闭，重开后可继续。':n?`给 ${n} 发消息…`:'输入消息，用 @节点 指定接收者…'}
async function applySetting(k,v){const n=tgtAgent();if(!n)return;
 if(k==='permission_mode'&&v==='yolo'&&localStorage.getItem('agentloom_yolo_ok')!=='1'){if(!confirm(YOLO_TEXT)){renderPills();return}localStorage.setItem('agentloom_yolo_ok','1')}
 if(!cur){newSettings[n]={...(newSettings[n]||{}),[k]:v};if(!v)delete newSettings[n][k];renderPills();return}
 const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/settings`,{method:'PUT',headers:jh,body:JSON.stringify({agent:n,settings:{[k]:v}})});
 if(r.ok){tset[n]=r.data.settings;renderPills();toast('已切换：'+({model:'模型',effort:'推理强度',permission_mode:'权限模式',cwd:'工作目录'}[k]||k)+' → '+(v||'默认'))}else toast('设置失败：'+errOf(r))}
function cycleMode(){const n=tgtAgent(),c=capsOf(n);if(!c)return;const order=['manual','acceptEdits','plan','yolo'].filter(id=>(c.permission_modes||[]).some(m=>m.id===id));
 if(!order.length)return;
 const curMode=curSettings(n).permission_mode||defsOf(n).permission_mode||'manual';const next=order[(order.indexOf(curMode)+1)%order.length];applySetting('permission_mode',next)}
function renderAtts(){$('atts').innerHTML=atts.map(a=>`<span class="att ${a.status}" title="${esc(a.err||a.name)}"><span>${esc(a.name)}</span><small>${a.status==='uploading'?Math.floor(100*a.done/Math.max(1,a.size))+'%':a.status==='error'?'失败':fmt(a.size)}</small><button type="button" data-rmatt="${a.key}" aria-label="移除">×</button>${a.status==='uploading'?`<i class="bar" style="width:${Math.floor(100*a.done/Math.max(1,a.size))}%"></i>`:''}</span>`).join('');renderDock()}
function workingHere(){return cur?names().filter(n=>{const a=agents[n];return a&&a.online&&a.working&&a.working.thread_id===cur}):[]}
function renderDock(){const w=workingHere(),typed=$('in').value.trim()||atts.length;const b=$('send');
 const stopMode=w.length&&!typed;b.classList.toggle('stop',!!stopMode);b.textContent=stopMode?'■':'↑';b.title=stopMode?'停止 (Esc)':'发送 (Enter)';b.disabled=!stopMode&&!typed;
 const st=$('status');if(w.length){const s=liveState(w[0]);st.hidden=false;st.innerHTML=`<span class="sp">✻</span><span>${esc(w[0])} ${esc(s.act)}…</span><small>${fmtSec(s.el)} · Esc 停止${w.length>1?` · 另有 ${w.length-1} 个节点在运行`:''}</small>`}else st.hidden=true;
 let todos=null;const r=w.length&&runs[w[0]]&&runs[w[0]].thread_id===cur?runs[w[0]]:null;if(r)for(const x of r.items)if(x.t==='tool'&&x.name==='TodoWrite'){const i=parseInput(x.input);if(Array.isArray(i.todos))todos=i.todos}
 const td=$('todos');if(todos&&todos.some(t=>t.status!=='completed')){td.hidden=false;td.innerHTML=todoList(todos)}else td.hidden=true}
const COMMANDS=[['/clear','清空当前 Agent 在本对话的上下文（新会话）'],['/model','切换模型，例如 /model opus'],['/effort','推理强度 low|medium|high|xhigh|max'],['/mode','权限模式 manual|acceptEdits|yolo|plan|auto|dontAsk'],['/cwd','工作目录，例如 /cwd /root/project'],['/project','把对话归到某个项目'],['/stop','停止正在运行的任务'],['/rename','重命名对话'],['/files','打开文件'],['/memory','共享记忆'],['/settings','更多会话设置'],['/search','搜索全部消息'],['/new','新建对话'],['/help','查看所有命令']];
async function runCommand(t){const [c,...rest]=t.trim().split(/\s+/);const arg=rest.join(' ').trim();const n=tgtAgent();
 switch(c){
  case'/clear':if(!cur||!n)return toast('请先进入对话并选择节点');{const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/reset_session`,{method:'POST',headers:jh,body:JSON.stringify({agent:n})});toast(r.ok?`已为 ${n} 开启新会话`:'失败：'+errOf(r))}return;
  case'/model':return applySetting('model',arg);case'/effort':return applySetting('effort',arg);case'/mode':return applySetting('permission_mode',arg);case'/cwd':return applySetting('cwd',arg);
  case'/project':if(!cur){newSettings['']={project:arg};return toast('将在发送第一条消息时生效')}{const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/settings`,{method:'PUT',headers:jh,body:JSON.stringify({agent:'',settings:{project:arg}})});toast(r.ok?'已归入项目 '+(arg||'未归类'):'失败')}return;
  case'/stop':return interrupt();case'/rename':return rename(arg);case'/files':return openFiles();case'/memory':return openMem();case'/settings':return openSettings();case'/search':return openSearch();case'/new':return home();
  case'/help':return toast(COMMANDS.map(x=>x[0]).join('  '));default:toast('未知命令：'+c+'（输入 /help 查看）')}}
function send(){const i=$('in');let t=i.value.trim();const ready=atts.filter(a=>a.status==='done');
 if(!t&&!ready.length&&workingHere().length)return interrupt();
 if(/^\/[a-z]+/.test(t)&&!ready.length){i.value='';autosize();$('ac').hidden=true;runCommand(t);return}
 if(atts.some(a=>a.status==='uploading'))return toast('附件仍在上传');
 if(!t&&!ready.length)return;if(!ws||ws.readyState!==1)return toast('尚未连接到服务器');
 const tg=tgtAgent();const hasMention=[...t.matchAll(/(?:^|[^\w.-])@([\w-]+)/g)].some(m=>agents[m[1]]);if(!hasMention&&tg)t=`@${tg} `+t;
 if(!hasMention&&!tg)return toast('请选择发给谁，或用 @节点 指定');
 if(ready.length)t+=(t?'\n\n':'')+ready.map(a=>`[附件] ${a.art.filename} (${fmt(a.art.size_bytes)}, ${a.art.id})`).join('\n');
 const msg={type:'message',sender:me,content:t,thread_id:cur};
 if(!cur){pendingNew=true;const s={};for(const[k,v]of Object.entries(newSettings))if(v&&Object.keys(v).length)s[k]=v;if(Object.keys(s).length)msg.settings=s}
 ws.send(JSON.stringify(msg));if(tg)localStorage.setItem('agentloom_tgt',tg);i.value='';autosize();atts=[];renderAtts()}
function autosize(){const i=$('in');i.style.height='auto';i.style.height=Math.min(i.scrollHeight,300)+'px';renderDock()}
async function interrupt(agent){if(!cur)return;const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/interrupt`,{method:'POST',headers:jh,body:JSON.stringify({agent:agent||null})});toast(r.ok&&r.data&&r.data.agents&&r.data.agents.length?'正在停止…':'没有正在运行的任务')}
function acUpdate(){const i=$('in'),before=i.value.slice(0,i.selectionStart),box=$('ac');let items=[];
 const sm=before.match(/^\/([a-z]*)$/);const mm=before.match(/(?:^|\s)@([\w-]*)$/);
 if(sm){acMode='cmd';items=COMMANDS.filter(c=>c[0].startsWith('/'+sm[1])).map(c=>({v:c[0],l:c[0],s:c[1]}))}
 else if(mm){acMode='at';items=names().filter(n=>n.toLowerCase().includes(mm[1].toLowerCase())).map(n=>({v:n,l:'@'+n,s:agents[n].online?'在线':'离线'}))}
 if(!items.length){box.hidden=true;return}acI=Math.min(acI,items.length-1);box.hidden=false;box.innerHTML=items.map((x,k)=>`<button type="button" class="${k===acI?'on':''}" data-a="${esc(x.v)}">${esc(x.l)}<small>${esc(x.s)}</small></button>`).join('')}
function acPick(v){const i=$('in'),p=i.selectionStart;let b;if(acMode==='cmd')b=v+' ';else b=i.value.slice(0,p).replace(/@[\w-]*$/,'@'+v+' ');i.value=b+i.value.slice(p);i.selectionStart=i.selectionEnd=b.length;$('ac').hidden=true;i.focus();autosize()}

/* ── uploads ── */
const hex=b=>[...new Uint8Array(b)].map(x=>x.toString(16).padStart(2,'0')).join('');
async function uploadFile(f,tid,prog){let sha='';
 if(window.crypto&&crypto.subtle&&f.size<=96*1024*1024){try{sha=hex(await crypto.subtle.digest('SHA-256',await f.arrayBuffer()))}catch(e){}}
 const init=await jfetch('/api/uploads',{method:'POST',headers:jh,body:JSON.stringify({filename:f.name||'file',size:f.size,content_type:f.type||'application/octet-stream',thread_id:tid||null,sha256:sha||null})});
 if(!init.ok)throw new Error(errOf(init));const id=init.data.upload_id,cs=init.data.chunk_size||8388608;let off=0,tries=0;
 while(off<f.size){const r=await api(`/api/uploads/${id}?offset=${off}`,{method:'PUT',headers:{'Content-Type':'application/octet-stream'},body:f.slice(off,Math.min(f.size,off+cs))}).catch(()=>null);
  if(r&&r.ok){off=(await r.json()).received;tries=0;prog(off);continue}
  if(r&&r.status===409){const s=await jfetch('/api/uploads/'+id);if(s.ok)off=s.data.received;if(++tries>8)throw new Error('上传冲突');continue}
  if(r&&r.status<500&&r.status!==0)throw new Error('HTTP '+r.status);if(++tries>6)throw new Error('网络中断');await sleep(1500*tries)}
 const c=await jfetch(`/api/uploads/${id}/complete`,{method:'POST'});if(!c.ok)throw new Error(errOf(c));return c.data.artifact}
function addFiles(list,toThread){for(const f of list){const a={key:Math.random().toString(36).slice(2),name:f.name||('粘贴-'+Date.now()+'.png'),size:f.size,done:0,status:'uploading'};
 const file=f.name?f:new File([f],a.name,{type:f.type});if(!toThread){atts.push(a);renderAtts()}
 uploadFile(file,cur,d=>{a.done=d;renderAtts()}).then(art=>{a.status='done';a.art=art;renderAtts();if(toThread){toast('已上传 '+art.filename);if($('fild').open)loadFiles()}}).catch(e=>{a.status='error';a.err=String(e.message||e);renderAtts();toast('上传失败：'+a.name+'（'+a.err+'）')})}}

/* ── websocket ── */
function notify(title,body){try{if(document.hidden&&window.Notification&&Notification.permission==='granted')new Notification(title,{body})}catch(e){}}
function onMsg(m){switch(m.type){
 case'registered':if(m.principal)princ=m.principal;if(m.agents)agents=m.agents;render();break;
 case'agents_update':agents=m.agents||{};renderSide();renderPills();scheduleLive();if(!cur)renderFeed();break;
 case'agent_status':{if(!m.agent)break;const a=agents[m.agent]=agents[m.agent]||{online:true,meta:{}};
  if(m.state==='working'||m.state==='queued'){const prev=a.working||{};a.working={...(prev.thread_id===m.thread_id?prev:{}),thread_id:m.thread_id,state:m.state,run_id:m.run_id||prev.run_id,started_at:prev.thread_id===m.thread_id&&prev.started_at?prev.started_at:m.timestamp}}
  else{a.working=null;if(m.state==='error')toast(m.agent+' 执行出错');const r=runs[m.agent];if(r)setTimeout(()=>{if(runs[m.agent]===r){r.finished=true;scheduleLive()}},4000)}
  renderSide();scheduleLive();break}
 case'run_event':if(m.agent&&m.event)applyEvent(m.agent,m.thread_id,m.run_id,m.event);break;
 case'agent_stream':if(m.agent&&m.delta&&!(runs[m.agent]&&runs[m.agent].run_id))applyEvent(m.agent,m.thread_id,'',{kind:'text',delta:m.delta});break;
 case'agent_usage':if(agents[m.agent]){agents[m.agent].usage=m.usage;renderSide()}break;
 case'thread_update':if(m.thread){threads[m.thread.id]={...(threads[m.thread.id]||{}),...m.thread};if(m.thread.id===cur){closed=!!m.thread.is_closed;tinfo={...tinfo,...m.thread};head()}else renderSide()}break;
 case'thread_settings':if(m.thread_id===cur){tset[m.agent]=m.settings||{};renderPills()}break;
 case'thread_deleted':delete threads[m.thread_id];if(cur===m.thread_id)home();else renderSide();break;
 case'approval_created':case'approval_updated':{const a=m.approval;if(!a)break;const i=apprs.findIndex(x=>x.id===a.id);i>=0?apprs[i]=a:apprs.unshift(a);
  if(m.type==='approval_created'&&canDecide(a)){if(a.thread_id!==cur)toast('有新的审批请求');notify('需要你的审批',a.summary||a.action)}renderDec();renderSide();scheduleLive();break}
 case'broadcast':{if(m.sender&&m.sender!=='system'&&agents[m.sender]){const r=runs[m.sender];if(r&&r.thread_id===m.thread_id)delete runs[m.sender]}
  if(!cur&&m.thread_id&&pendingNew&&m.sender===me){cur=m.thread_id;pendingNew=false;msgs=[];tset={...newSettings};newSettings={};tinfo={topic:(m.content||'').replace(/^@[\w-]+\s*/,'').slice(0,60)};if($('tgt').value)localStorage.setItem('agentloom_tgt_'+cur,$('tgt').value);head()}
  if(m.thread_id&&m.thread_id!==cur){unread[m.thread_id]=(unread[m.thread_id]||0)+1;renderSide();if(m.role==='agent'&&catOf(threads[m.thread_id])==='work')notify(m.sender+' 回复了',plain(m.content).slice(0,120));break}
  if(!cur)break;msgs.push(m);if(m.role==='agent'&&document.hidden)notify(m.sender+' 回复了',plain(m.content).slice(0,120));renderFeed(m.sender===me);head();break}
 case'artifact_added':{const a=m.artifact;if(a&&a.id){mediaMetaCache.set(a.id,a);if(a.thread_id&&a.thread_id===cur){fileCount++;tinfo.artifacts=[...(tinfo.artifacts||[]).filter(x=>x.id!==a.id),a];head();hydrateMedia()}}if($('fild').open)loadFiles();break}
 case'artifact_deleted':if(m.thread_id===cur&&fileCount>0){fileCount--;head()}break;
 case'memory_updated':case'memory_deleted':if($('memd').open)loadMems();break;
 case'error':toast(m.error||'连接异常');if(/token|secret/i.test(m.error||''))logout()}}
function connect(){clearTimeout(rt);ws&&ws.close();ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws');renderSide();
 ws.onopen=()=>{ws.send(JSON.stringify({type:'register',agent_name:'web-ui-'+Math.random().toString(36).slice(2,8),role:'human',token}));loadAll()};
 ws.onmessage=e=>onMsg(JSON.parse(e.data));ws.onclose=()=>{renderSide();if(token)rt=setTimeout(connect,3000)}}
setInterval(()=>{if(ws&&ws.readyState===1)ws.send(JSON.stringify({type:'heartbeat'}))},30000);
async function loadAll(){const [t,a,ag,c]=await Promise.all([jfetch('/api/threads'),jfetch('/api/approvals?status=pending'),jfetch('/api/agents'),jfetch('/api/config')]);
 if(ag.ok)agents=ag.data;if(t.ok)threads=t.data;if(a.ok)apprs=a.data.approvals||[];if(c.ok)hubcfg=c.data;head();renderDec();if(cur&&!msgs.length)select(cur);else renderFeed()}
async function login(t){const r=await fetch('/api/auth/whoami',{headers:{'X-Token':t}}).catch(()=>null);
 if(!r||!r.ok){$('auth').hidden=false;$('autherr').textContent=r&&r.status===429?'尝试次数过多，请稍后再试。':'口令无效或已失效。';localStorage.removeItem('agentloom_token');return}
 token=t;localStorage.setItem('agentloom_token',t);princ=await r.json();if(!localStorage.getItem('agentloom_sender')&&princ.name&&princ.name!=='admin')me=princ.name;
 $('auth').hidden=true;connect();home()}
function logout(){localStorage.removeItem('agentloom_token');token='';clearTimeout(rt);ws&&ws.close();ws=null;$('auth').hidden=false}


/* ── workspace panel ── */
let wsState={agent:'',path:'',file:null,editing:false};
const fsAgents=()=>names().filter(n=>agents[n].online&&((capsOf(n)||{}).features||[]).includes('fs'));
function openWs(){if(!cur)return toast('请先打开一个对话');const l=fsAgents();if(!l.length)return toast('当前没有支持工作区的节点在线');
 if(!l.includes(wsState.agent))wsState.agent=l.includes(tgtAgent())?tgtAgent():l[0];
 $('wsa').innerHTML=l.map(n=>`<option value="${esc(n)}">${esc(n)}</option>`).join('');$('wsa').value=wsState.agent;$('wsp').hidden=false;wsList(wsState.path||'')}
const fsq=(op,path)=>jfetch(`/api/threads/${encodeURIComponent(cur)}/fs?`+new URLSearchParams({agent:wsState.agent,op,path}));
async function wsList(path){$('wsview').hidden=true;$('wslist').hidden=false;$('wscrumb').hidden=false;$('wslist').innerHTML='<p class="note" style="padding:8px">加载中…</p>';
 const r=await fsq('list',path);if(!r.ok){$('wslist').innerHTML=`<p class="note" style="padding:8px">${esc(errOf(r))}</p>`;return}
 const d=r.data;wsState.path=d.path;const rel=d.path.slice(d.root.length).split('/').filter(Boolean);let acc=d.root.replace(/\/$/,'');
 let crumb=`<button type="button" data-wsp="${esc(d.root)}">${esc(d.root)}</button>`;rel.forEach(seg=>{acc+='/'+seg;crumb+=`/<button type="button" data-wsp="${esc(acc)}">${esc(seg)}</button>`});
 if(d.roots.length>1)crumb+=' '+d.roots.filter(x=>x!==d.root).map(x=>`<button type="button" data-wsp="${esc(x)}">[${esc(x)}]</button>`).join(' ');
 $('wscrumb').innerHTML=crumb;const base=d.path.replace(/\/$/,'');
 const rows=d.entries.map(e=>{const full=base+'/'+e.name;if(e.blocked)return`<div class="we blocked" title="受保护的路径，不能查看"><i>⊘</i><span>${esc(e.name)}</span></div>`;
  return e.type==='dir'?`<button type="button" class="we" data-wsp="${esc(full)}"><i>▸</i><span>${esc(e.name)}/</span></button>`:`<button type="button" class="we" data-wsf="${esc(full)}"><i>·</i><span>${esc(e.name)}</span><small>${e.type==='file'?fmt(e.size):esc(e.type)}</small></button>`}).join('');
 $('wslist').innerHTML=(d.parent?`<button type="button" class="we" data-wsp="${esc(d.parent)}"><i>↰</i><span>..</span></button>`:'')+(rows||'<p class="note" style="padding:8px">空目录</p>')+(d.truncated?'<p class="note">只显示前 2000 项</p>':'')}
async function wsOpen(path){$('wslist').hidden=true;$('wscrumb').hidden=true;$('wsview').hidden=false;$('wsbody').innerHTML='<p class="note">加载中…</p>';$('wsname').textContent=path.split('/').pop();$('wsname').title=path;$('wsacts').innerHTML='';
 const r=await fsq('read',path);if(!r.ok){$('wsbody').innerHTML=`<p class="note">${esc(errOf(r))}</p>`;return}
 wsState.file=r.data;wsState.editing=false;renderWsFile()}
function renderWsFile(){const f=wsState.file;if(!f)return;const acts=['<button type="button" class="btn sm" data-wsins>插入到消息</button>','<button type="button" class="btn sm" data-wsexp>下载</button>'];
 if(canControl()&&f.writable&&!f.binary&&!f.truncated)acts.push(wsState.editing?'<button type="button" class="btn sm pri" data-wssave>保存</button><button type="button" class="btn sm" data-wscancel>取消</button>':'<button type="button" class="btn sm" data-wsedit>编辑</button>');
 $('wsacts').innerHTML=acts.join('');
 const info=`<p class="note">${fmt(f.size)} · 修改于 ${new Date(f.mtime*1000).toLocaleString('zh-CN')}${f.truncated?' · 只显示前 2 MB':''}${f.writable?'':' · 只读'}</p>`;
 let body;if(f.encoding==='base64'&&/^image\//.test(f.mime||''))body=`<img src="data:${esc(f.mime)};base64,${esc(f.content)}" alt="">`;
 else if(f.binary)body='<p class="hint">二进制文件，不能直接预览，可以下载。</p>';
 else if(wsState.editing)body=`<textarea id="wsedit" spellcheck="false">${esc(f.content)}</textarea>`;
 else if(/\.md$/i.test(f.path))body=`<div class="md">${formatContent(f.content)}</div>`;
 else{const lines=f.content.split('\n');if(lines.length>1&&lines[lines.length-1]==='')lines.pop();body=`<div class="code">${lines.slice(0,20000).map(l=>`<div>${esc(l)}</div>`).join('')}</div>`}
 $('wsbody').innerHTML=info+body;if(wsState.editing)$('wsedit').focus()}
async function wsSave(){const f=wsState.file,content=$('wsedit').value;const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/fs`,{method:'PUT',headers:jh,body:JSON.stringify({agent:wsState.agent,path:f.path,content,expected_mtime:f.mtime})});
 if(!r.ok)return toast('保存失败：'+errOf(r));toast('已保存');wsOpen(f.path)}
async function wsExport(){const f=wsState.file;toast('正在准备下载…');const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/fs/export`,{method:'POST',headers:jh,body:JSON.stringify({agent:wsState.agent,path:f.path})});if(!r.ok)return toast('导出失败：'+errOf(r));dl(r.data.artifact.id,r.data.artifact.filename)}
function wsInsert(){const i=$('in');i.value+=(i.value&&!/\s$/.test(i.value)?' ':'')+'`'+wsState.file.path+'` ';autosize();i.focus()}
/* ── dialogs ── */
async function openSettings(){let data={settings:{},agent_caps:{}};
 if(cur){const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/settings`);if(r.ok)data=r.data}
 else{data.settings=JSON.parse(JSON.stringify(newSettings));data.agent_caps=Object.fromEntries(names().filter(capsOf).map(n=>[n,capsOf(n)]))}
 const hasSet=c=>!!(c&&((c.models||[]).some(m=>m.id)||(c.efforts||[]).length||(c.permission_modes||[]).length||(c.features||[]).includes('settings')));
 const caps=data.agent_caps||{},tg=tgtAgent();const list=Object.keys(caps).filter(n=>hasSet(caps[n])).sort((a,b)=>(b===tg)-(a===tg)||a.localeCompare(b));
 $('sethint').textContent=cur?'模型与权限立即生效；推理强度、工作目录和附加提示会在下一轮生效（支持长会话的节点会保留上下文自动重启）。':'这些设置会随新对话的第一条消息一起生效。';
 $('setbody').innerHTML=list.map(n=>{const c=caps[n]||{},s=(data.settings||{})[n]||{},d=c.defaults||{},feats=c.features||[];
  const dd={...d,...((agents[n]||{}).node_defaults||{})};
  const o1=(o,v)=>`<option value="${esc(o.id)}"${String(v||'')===String(o.id)?' selected':''}${o.desc?` title="${esc(o.desc)}"`:''}>${esc(o.label)}${o.desc&&o.id?' — '+esc(o.desc):''}</option>`;
  const sel=(k,opts)=>`<select data-k="${k}">${opts.filter(o=>!o.advanced).map(o=>o1(o,s[k])).join('')}${opts.some(o=>o.advanced)?`<optgroup label="高级">${opts.filter(o=>o.advanced).map(o=>o1(o,s[k])).join('')}</optgroup>`:''}</select>`;
  const models=[{id:'',label:'默认'+(dd.model?`（${modelLabel(c,dd.model)}）`:'')},...(c.models||[]).filter(m=>m.id)];if(s.model&&!models.some(m=>m.id===s.model))models.push({id:s.model,label:s.model});
  const modes=[{id:'',label:'默认'+(dd.permission_mode?`（${modeLabel(c,dd.permission_mode)}）`:'')},...(c.permission_modes||[])];
  const effs=effortsFor(c,s.model,dd.model);
  const fields=[`<label class="fld">模型${sel('model',models)}</label>`];
  if((c.efforts||[]).length||effs.length)fields.push(`<label class="fld" data-eff-fld="1"${effs.length?'':' hidden'}>推理强度${effortSlider(effs,s.effort,dd.effort)}</label>`);
  if((c.permission_modes||[]).length)fields.push(`<label class="fld">权限模式${sel('permission_mode',modes)}</label>`);
  if(feats.includes('cwd')||dd.cwd||s.cwd)fields.push(`<label class="fld">工作目录<input data-k="cwd" value="${esc(s.cwd||'')}" placeholder="${esc(dd.cwd||'~')}"></label>`);
  const resetBtn=cur&&feats.includes('sessions')?`<button type="button" class="btn sm" data-reset="${esc(n)}" style="align-self:flex-end">新会话（清空上下文）</button>`:'';
  return`<fieldset data-agent="${esc(n)}"><legend style="color:${col(n)}">${esc(n)}</legend><div class="grid4">${fields.join('')}</div>
  <div class="row2"><label class="fld" style="flex:1">附加系统提示<input data-k="system_prompt" value="${esc(s.system_prompt||'')}" placeholder="可选，例如：回答用中文，先给结论"></label>${resetBtn}</div></fieldset>`}).join('')||'<p class="hint">没有支持会话设置的节点在线（需要支持 settings 的 Worker，例如 claude / codex / hermes）。</p>';
 revWasActive=false;if(cur&&canControl()){const g=((await jfetch(`/api/threads/${encodeURIComponent(cur)}/agent-approvals`)).data||{}).grant;revWasActive=!!(g&&g.active);$('setbody').insertAdjacentHTML('beforeend',reviewFieldset(g))}
 $('proj').value=((data.settings||{})['']||{}).project||'';$('setd').showModal()}
function reviewFieldset(g){const on=!!(g&&g.active),ap=(g&&g.approvers||[]).join(', '),left=g&&g.remaining_seconds!=null?Math.round(g.remaining_seconds/60):null;
 const st=g?(on?`生效中：已用 ${g.used}/${g.max_decisions} 次，剩余约 ${left} 分钟`:`已失效（${g.used>=g.max_decisions?'次数用完':'已过期'}）`):'未开启';
 return`<fieldset id="revfs"><legend>🤖 智能体互审</legend><p class="hint">开启后，名单里的智能体可以互相审批本对话中的<b>非高危</b>请求：必须写理由、不能批自己的请求、“总是允许”会降级为单次允许。高危操作（策略强制确认、规则命中）始终只能由人审批。到期或次数用完自动失效，每次决定都会记录在对话里。</p>
 <label class="fld" style="flex-direction:row;gap:8px;align-items:center"><input type="checkbox" id="reven"${on?' checked':''}>开启互审</label>
 <div class="grid4"><label class="fld">审查者（节点名或 MCP 凭证名，逗号分隔，* 为全部）<input id="revap" value="${esc(ap||names().join(', '))}"></label><label class="fld">有效期（分钟）<input id="revmin" type="number" min="1" value="${g&&g.expires_at&&on?Math.max(1,left||1):120}"></label><label class="fld">最多审批次数<input id="revmax" type="number" min="1" value="${g?g.max_decisions:20}"></label></div><p class="note">${esc(st)}</p></fieldset>`}
async function saveReview(){if(!$('revfs'))return true;const en=$('reven').checked,u=`/api/threads/${encodeURIComponent(cur)}/agent-approvals`;
 if(en){const approvers=$('revap').value.split(/[,，\s]+/).map(x=>x.trim()).filter(Boolean);if(!approvers.length){toast('请填写审查者');return false}
  const r=await jfetch(u,{method:'PUT',headers:jh,body:JSON.stringify({approvers,minutes:+$('revmin').value||120,max_decisions:+$('revmax').value||20})});return r.ok}
 if(revWasActive){const r=await jfetch(u,{method:'DELETE'});return r.ok}return true}
function effortName(v,def){return v?(EFFORT[v]||v):'默认'+(def?`（${EFFORT[def]||def}）`:'')}
function effortSlider(effsOrCaps,val,def){const list=Array.isArray(effsOrCaps)?effsOrCaps:((effsOrCaps&&effsOrCaps.efforts)||[]);const levels=['',...list],i=Math.max(0,levels.indexOf(val||''));
 const effDef=def&&list.includes(def)?def:'';
 return`<span class="slider" data-def="${esc(effDef)}"><input type="range" min="0" max="${levels.length-1}" step="1" value="${i}" data-levels="${esc(levels.join(','))}" aria-label="推理强度"><output>${esc(effortName(levels[i],effDef))}</output><input type="hidden" data-k="effort" value="${esc(levels[i])}"></span>`}
function syncSlider(r){const sl=r.closest('.slider'),v=r.dataset.levels.split(',')[r.value]||'';sl.querySelector('[data-k=effort]').value=v;sl.querySelector('output').textContent=effortName(v,sl.dataset.def)}
async function saveSettings(){document.querySelectorAll('#setbody .slider input[type=range]').forEach(syncSlider);
 if([...document.querySelectorAll('#setbody select[data-k=permission_mode]')].some(x=>x.value==='yolo')&&localStorage.getItem('agentloom_yolo_ok')!=='1'){if(!confirm(YOLO_TEXT))return;localStorage.setItem('agentloom_yolo_ok','1')}
 const all={};document.querySelectorAll('#setbody fieldset[data-agent]').forEach(fs=>{const s={};fs.querySelectorAll('[data-k]').forEach(el=>{s[el.dataset.k]=el.value.trim()});all[fs.dataset.agent]=s});const proj=$('proj').value.trim();
 if(!cur){newSettings={...all,'':{project:proj}};$('setd').close();renderPills();toast('设置将在发送第一条消息时生效');return}
 let ok=true;for(const[a,s]of Object.entries(all)){const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/settings`,{method:'PUT',headers:jh,body:JSON.stringify({agent:a,settings:s})});if(r.ok)tset[a]=r.data.settings;else ok=false}
 const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/settings`,{method:'PUT',headers:jh,body:JSON.stringify({agent:'',settings:{project:proj}})});if(!r.ok)ok=false;if(!await saveReview())ok=false;
 $('setd').close();renderPills();toast(ok?'已保存':'部分设置保存失败')}
function openFiles(){$('fild').showModal();loadFiles()}
async function loadFiles(){const r=await jfetch('/api/artifacts'+(cur?'?thread_id='+encodeURIComponent(cur):''));const l=(r.data&&r.data.artifacts)||[],q=$('filq').value.trim().toLowerCase();
 if(cur){fileCount=l.length;head()}
 $('filhint').textContent=cur?'本对话的所有文件。Agent 会自动下载最近的文件；消息里写上文件 id 也能让它取用。':'你能看到的全部文件。';
 $('fillist').innerHTML=l.filter(a=>!q||a.filename.toLowerCase().includes(q)).map(a=>`<div class="li"><div class="lx"><b>${esc(a.filename)}</b><small>${fmt(a.size_bytes)} · ${esc(a.uploader)} · ${ago(a.created_at)} · ${esc(a.id)}</small></div><button type="button" class="btn sm" data-pv="${esc(a.id)}">预览</button><button type="button" class="btn sm" data-f="${esc(a.id)}" data-fn="${esc(a.filename)}">下载</button><button type="button" class="btn sm no" data-rmf="${esc(a.id)}">删除</button></div>`).join('')||'<p class="hint">暂无文件。把文件拖进对话框即可上传。</p>'}
async function preview(id){const r0=await jfetch('/api/artifacts/'+encodeURIComponent(id));if(!r0.ok)return toast('无法读取文件信息');const meta=r0.data;pvArt=meta;$('pvh').textContent=meta.filename;const box=$('pv');box.innerHTML='<p class="hint">加载中…</p>';$('pvd').showModal();
 const t=(meta.content_type||'').split(';')[0].toLowerCase(),media=/^(image\/(png|jpe?g|gif|webp|bmp)|video\/(mp4|webm)|audio\/(mpeg|wav))$/.test(t);
 if(media){if(meta.size_bytes>200*1024*1024){box.innerHTML='<p class="hint">文件过大，请下载查看。</p>';return}const r=await api(`/api/artifacts/${encodeURIComponent(id)}/download?inline=1`);if(!r.ok){box.textContent='预览失败';return}const u=URL.createObjectURL(await r.blob());box.innerHTML=/^image/.test(t)?`<img src="${u}" alt="">`:/^video/.test(t)?`<video src="${u}" controls></video>`:`<audio src="${u}" controls></audio>`;return}
 const r=await api(`/api/artifacts/${encodeURIComponent(id)}/download?inline=1`,{headers:{Range:'bytes=0-524287'}});if(!r.ok){box.textContent='预览失败';return}
 const buf=new Uint8Array(await r.arrayBuffer());if(buf.slice(0,4000).some(b=>b===0)){box.innerHTML='<p class="hint">二进制文件，请下载查看。</p>';return}
 const txt=new TextDecoder().decode(buf);box.innerHTML=(/\.md$/i.test(meta.filename)?`<div class="md">${formatContent(txt)}</div>`:`<pre>${esc(txt)}</pre>`)+(meta.size_bytes>524288?'<p class="hint">仅显示前 512 KB。</p>':'')}
async function dl(id,name){toast('开始下载 '+(name||id));const r=await api(`/api/artifacts/${encodeURIComponent(id)}/download`).catch(()=>null);if(!r||!r.ok)return toast('下载失败');const u=URL.createObjectURL(await r.blob()),a=document.createElement('a');a.href=u;a.download=name||id;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(u),8000)}
function openMem(){$('memd').showModal();loadMems()}
async function loadMems(){const q=$('mq').value.trim(),all=$('mall').checked;const qs=[q?'q='+encodeURIComponent(q):'',all?'include_superseded=true':''].filter(Boolean).join('&');
 const r=await jfetch('/api/memories'+(qs?'?'+qs:''));memCache=(r.data&&r.data.memories)||[];$('mdedupe').hidden=!canControl();
 $('mlist').innerHTML=memCache.map(m=>{const hist=(m.history||[]);const old=!!m.superseded_by;
  return`<div class="li${old?' off':''}"><div class="lx"><b>${m.pinned?'<span class="badge">📌 核心</span>':''}<span class="badge">${esc(m.scope)}</span>${esc(m.title)}${m.revision>1?` <small>v${m.revision}</small>`:''}${old?' <small>（已失效，被 '+esc(m.superseded_by)+' 取代）</small>':''}</b><p>${esc(m.content)}</p>
  <small>${esc(m.created_by)} · ${ago(m.updated_at)}${m.use_count?` · 已注入 ${m.use_count} 次`:''}</small>${hist.length?`<details class="mh"><summary>历史版本（${hist.length}）</summary>${hist.map(h=>`<div class="note"><b>${esc(h.title||'')}</b> · ${ago(h.updated_at)}${h.by?' · '+esc(h.by):''}<br>${esc(h.content||'')}</div>`).join('')}</details>`:''}</div>
  ${old?`<button type="button" class="btn sm" data-mrestore="${esc(m.id)}">恢复</button>`:`<button type="button" class="btn sm" data-mpin="${esc(m.id)}" data-v="${m.pinned?'0':'1'}">${m.pinned?'取消核心':'设为核心'}</button><button type="button" class="btn sm" data-me="${esc(m.id)}">编辑</button>`}<button type="button" class="btn sm no" data-md="${esc(m.id)}">删除</button></div>`}).join('')||`<p class="hint">${q?'没有匹配的记忆':'还没有记忆'}</p>`}
async function memPatch(id,body,msg){const r=await jfetch('/api/memories/'+encodeURIComponent(id),{method:'PATCH',headers:jh,body:JSON.stringify(body)});toast(r.ok?msg:'操作失败：'+errOf(r));loadMems()}
async function dedupeMems(){const r=await jfetch('/api/memories/dedupe',{method:'POST',headers:jh,body:JSON.stringify({dry_run:true})});if(!r.ok)return toast('无法检查：'+errOf(r));
 const g=r.data.groups||[];if(!g.length)return toast('没有发现重复的记忆');
 const lines=g.slice(0,8).map(x=>`· [${x.scope}] 保留「${x.keep.title}」，合并 ${x.supersede.length} 条`).join('\n');
 if(!confirm(`发现 ${g.length} 组重复：\n${lines}${g.length>8?'\n…':''}\n\n被合并的记忆会标记为“已失效”（可在“显示已失效”里恢复），确定执行？`))return;
 const r2=await jfetch('/api/memories/dedupe',{method:'POST',headers:jh,body:JSON.stringify({dry_run:false})});toast(r2.ok?`已合并 ${r2.data.superseded} 条重复记忆`:'清理失败');loadMems()}
async function saveMem(){const body={scope:$('mscope').value.trim()||'global',title:$('mtitle').value.trim(),content:$('mcontent').value.trim(),pinned:$('mpin').checked};if(!body.content)return toast('请填写内容');
 const r=editingMem?await jfetch('/api/memories/'+encodeURIComponent(editingMem),{method:'PATCH',headers:jh,body:JSON.stringify(body)}):await jfetch('/api/memories',{method:'POST',headers:jh,body:JSON.stringify({...body,dedupe:true})});
 if(!r.ok)return toast('保存失败：'+errOf(r));if(!editingMem&&r.data.action&&r.data.action!=='inserted')toast(r.data.action==='merged'?'内容与已有记忆相似，已合并更新':'同名记忆已更新');$('mpin').checked=false;editingMem=null;$('medit').textContent='';$('madd').textContent='添加';$('mtitle').value='';$('mcontent').value='';loadMems()}
function openSearch(){$('srd').showModal();$('srq').focus()}
async function runSearch(){const q=$('srq').value.trim();if(q.length<2){$('srlist').innerHTML='';return}const r=await jfetch('/api/search?q='+encodeURIComponent(q));const l=(r.data&&r.data.results)||[];
 $('srlist').innerHTML=l.map(x=>`<div class="li"><div class="lx"><b>${esc(x.topic||x.thread_id)}</b><p>${esc(x.sender)}：${esc(x.content)}</p><small>${ago(x.timestamp)}</small></div><button type="button" class="btn sm" data-goto="${esc(x.thread_id)}">打开</button></div>`).join('')||'<p class="hint">没有找到</p>'}
async function loadTk(){const r=await jfetch('/api/tokens'),b=$('tkl');if(!r.ok){b.textContent='无权查看。';return}
 const l=r.data.tokens||[];b.innerHTML=l.map(t=>`<div class="li"><div class="lx"><b>${esc(t.name)} <span class="badge">${esc(t.role)}</span> <span class="badge">${t.kind==='agent'||(!t.kind&&t.role==='worker')?'🤖 智能体':'人类'}</span>${t.revoked?'（已吊销）':''}</b><small>${esc(t.token_prefix)} · 节点 ${esc((t.allowed_agents||['*']).join(','))}</small></div>${t.revoked||t.role==='admin'?'':`<button type="button" class="btn sm" data-kd="${esc(t.id)}" data-kv="${t.kind==='agent'?'human':'agent'}">${t.kind==='agent'?'标为人类':'标为智能体'}</button>`}${t.revoked?'':`<button type="button" class="btn sm no" data-rv="${esc(t.id)}">吊销</button>`}</div>`).join('')||'<p class="hint">暂无子凭证。</p>'}
async function mkTk(){const name=$('tn').value.trim(),al=$('ta').value.split(',').map(x=>x.trim()).filter(Boolean);if(!name)return toast('请填写名称');
 const r=await jfetch('/api/tokens',{method:'POST',headers:jh,body:JSON.stringify({name,role:$('tr').value,allowed_agents:al.length?al:['*'],kind:$('tkind').value})});if(!r.ok)return toast(errOf(r)||'签发失败');const d=r.data;
 issued=d;$('tn').value='';$('iss').innerHTML=`<div class="issued">${esc(d.token)}</div><p class="hint">只显示这一次，请立即保存。</p><div class="row2"><button type="button" class="btn sm pri" data-cp="t">复制口令</button>${d.mcp_config?'<button type="button" class="btn sm" data-cp="m">复制 MCP 配置</button>':d.worker_command?'<button type="button" class="btn sm" data-cp="w">复制 Worker 命令</button>':''}</div>`;loadTk()}
async function setTkKind(id,kind){const r=await jfetch('/api/tokens/'+encodeURIComponent(id),{method:'PATCH',headers:jh,body:JSON.stringify({kind})});toast(r.ok?'已更新':'更新失败');loadTk()}
let agEdit='';function openAgentLabel(n){n=n||tgtAgent()||names()[0];if(!n)return toast('还没有节点');agEdit=n;
 $('agsel').innerHTML=names().map(x=>`<option value="${esc(x)}">${esc(x)}</option>`).join('');$('agsel').value=n;
 const a=agents[n]||{},m=a.meta||{},c=capsOf(n),nd=a.node_defaults||{},wd=(c&&c.defaults)||{};$('agr').value=m.region||'';$('agm').value=m.mono||'';$('agc').value=m.color||'';
 const so=(opts,v)=>opts.map(o=>`<option value="${esc(o.id)}"${String(v||'')===String(o.id)?' selected':''}>${esc(o.label)}</option>`).join('');
 const hasDef=!!(c&&((c.models||[]).some(m=>m.id)||(c.efforts||[]).length||(c.permission_modes||[]).length||(c.features||[]).includes('settings')));
 const defFields=[];
 if(hasDef){
  const effs=effortsFor(c,nd.model,wd.model);
  defFields.push(`<label class="fld">默认模型<select id="agdm">${so([{id:'',label:'节点自身默认'+(wd.model?`（${modelLabel(c,wd.model)}）`:'')},...(c.models||[]).filter(x=>x.id)],nd.model)}</select></label>`);
  if((c.efforts||[]).length||effs.length)defFields.push(`<label class="fld" id="agde-fld"${effs.length?'':' hidden'}>默认推理强度<select id="agde">${so([{id:'',label:'节点自身默认'+(wd.effort&&effs.includes(wd.effort)?`（${EFFORT[wd.effort]||wd.effort}）`:'')},...effs.map(e=>({id:e,label:EFFORT[e]||e}))],effs.includes(nd.effort)?nd.effort:'')}</select></label>`);
  if((c.permission_modes||[]).length)defFields.push(`<label class="fld">默认权限模式<select id="agdp">${so([{id:'',label:'节点自身默认'+(wd.permission_mode?`（${modeLabel(c,wd.permission_mode)}）`:'')},...(c.permission_modes||[])],nd.permission_mode)}</select></label>`);
 }
 $('agdef').innerHTML=hasDef?`<div class="grid4">${defFields.join('')}</div>
  <p class="hint">优先级：对话里的设置 &gt; 这里的节点默认 &gt; 节点启动参数。修改后会立即推送给该节点最近 24 小时内活跃的会话。</p>`:'<p class="hint">该节点不支持会话设置。</p>';
 if($('agdm')&&$('agde')){$('agdm').onchange=()=>{const ne=effortsFor(c,$('agdm').value,wd.model),curE=$('agde').value;$('agde-fld').hidden=!ne.length;$('agde').innerHTML=so([{id:'',label:'节点自身默认'+(wd.effort&&ne.includes(wd.effort)?`（${EFFORT[wd.effort]||wd.effort}）`:'')},...ne.map(e=>({id:e,label:EFFORT[e]||e}))],ne.includes(curE)?curE:'')}}
 if(!$('agd').open)$('agd').showModal()}
async function saveAgentLabel(){const body={region:$('agr').value.trim(),mono:$('agm').value.trim(),color:$('agc').value.trim()};
 if($('agdp')&&$('agdp').value==='yolo'&&localStorage.getItem('agentloom_yolo_ok')!=='1'){if(!confirm(YOLO_TEXT))return;localStorage.setItem('agentloom_yolo_ok','1')}
 const r=await jfetch(`/api/agents/${encodeURIComponent(agEdit)}/meta`,{method:'PATCH',headers:jh,body:JSON.stringify(body)});if(!r.ok)return toast(errOf(r)||'保存失败');
 if($('agdm')){const dv={model:$('agdm').value,effort:$('agde')?$('agde').value:'',permission_mode:$('agdp')?$('agdp').value:''};
  const r2=await jfetch(`/api/agents/${encodeURIComponent(agEdit)}/defaults`,{method:'PUT',headers:jh,body:JSON.stringify(dv)});if(!r2.ok)return toast(errOf(r2)||'默认值保存失败');
  if(agents[agEdit])agents[agEdit].node_defaults=r2.data.defaults;renderPills()}
 $('agd').close();toast('节点设置已保存（持久生效）')}
async function restart(n){const r=await jfetch(`/api/agents/${encodeURIComponent(n)}/control`,{method:'POST',headers:jh,body:JSON.stringify({action:'restart'})});toast(r.ok?'已向 '+n+' 发送重启指令':'重启失败')}
async function toggleClosed(){const a=closed?'reopen':'close',r=await jfetch(`/api/thread/${encodeURIComponent(cur)}/${a}`,{method:'POST'});if(r.ok){closed=!closed;head()}else toast('操作失败')}
async function delThread(){if(!cur||!confirm('删除这个对话及其中的所有消息和文件？此操作不可撤销。'))return;const r=await jfetch('/api/threads/'+encodeURIComponent(cur),{method:'DELETE'});if(r.ok){delete threads[cur];home();toast('已删除')}else toast('删除失败：'+errOf(r))}
async function rename(v){if(!cur)return;const name=(v||prompt('对话名称',$('title').textContent)||'').trim();if(!name)return;const r=await jfetch('/api/threads/'+encodeURIComponent(cur),{method:'PATCH',headers:jh,body:JSON.stringify({topic:name})});if(r.ok){tinfo.topic=name;head()}else toast('重命名失败')}
let theme=localStorage.getItem('agentloom_theme')||'auto';
function applyTheme(){document.documentElement.dataset.theme=theme==='auto'?'':theme;$('th').textContent={auto:'◐ 主题：跟随系统',light:'◐ 主题：浅色',dark:'◐ 主题：深色'}[theme]}

function boot(){
 $('authf').onsubmit=e=>{e.preventDefault();try{if(window.Notification&&Notification.permission==='default')Notification.requestPermission()}catch(x){}login($('tok').value.trim())};
 $('out').onclick=logout;$('new').onclick=home;
 $('menu').onclick=()=>isMobile()?$('app').classList.toggle('open'):$('app').classList.toggle('collapsed');$('hide').onclick=()=>isMobile()?$('app').classList.remove('open'):$('app').classList.add('collapsed');
 $('box').onsubmit=e=>{e.preventDefault();send()};
 $('in').onkeydown=e=>{const ac=$('ac');if(!ac.hidden){const bs=[...ac.children];if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();acI=(acI+(e.key==='ArrowDown'?1:-1)+bs.length)%bs.length;acUpdate();return}if((e.key==='Enter'&&acMode==='at')||e.key==='Tab'){e.preventDefault();acPick(bs[acI].dataset.a);return}if(e.key==='Escape'){ac.hidden=true;return}}
  if(e.key==='Tab'&&e.shiftKey){e.preventDefault();cycleMode();return}
  if(e.key==='Escape'&&workingHere().length){e.preventDefault();interrupt();return}
  if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send()}};
 $('in').oninput=()=>{acI=0;autosize();acUpdate()};
 $('in').onpaste=e=>{const fs=[...((e.clipboardData&&e.clipboardData.files)||[])];if(fs.length){e.preventDefault();addFiles(fs)}};
 $('tgt').onchange=()=>{$('tgt').dataset.user='1';if(cur)localStorage.setItem('agentloom_tgt_'+cur,$('tgt').value);else localStorage.setItem('agentloom_tgt',$('tgt').value);renderPills();if(!cur)renderFeed()};
 $('pm').onchange=()=>applySetting('model',$('pm').value);$('pe').onchange=()=>applySetting('effort',$('pe').value);$('pp').onchange=()=>applySetting('permission_mode',$('pp').value);
 $('att').onclick=()=>{$('file').dataset.thread='';$('file').click()};
 $('file').onchange=e=>{const fs=[...e.target.files];const toThread=!!e.target.dataset.thread;e.target.value='';if(fs.length)addFiles(fs,toThread)};
 let dragN=0;
 document.addEventListener('dragenter',e=>{if([...((e.dataTransfer&&e.dataTransfer.types)||[])].includes('Files')){dragN++;$('drop').hidden=false}});
 document.addEventListener('dragleave',()=>{if(--dragN<=0){dragN=0;$('drop').hidden=true}});
 document.addEventListener('dragover',e=>{if([...((e.dataTransfer&&e.dataTransfer.types)||[])].includes('Files'))e.preventDefault()});
 document.addEventListener('drop',e=>{dragN=0;$('drop').hidden=true;if(e.dataTransfer&&e.dataTransfer.files&&e.dataTransfer.files.length){e.preventDefault();addFiles([...e.dataTransfer.files])}});
 document.addEventListener('toggle',e=>{const d=e.target;if(d&&d.dataset&&d.dataset.k){d.open?openTools.add(d.dataset.k):openTools.delete(d.dataset.k)}},true);
 document.addEventListener('click',e=>{const x=s=>e.target.closest(s);let el;
  if(el=x('[data-a]'))acPick(el.dataset.a);
  else if(el=x('[data-opentk]'))$('tk').click();
  else if(el=x('[data-rv]'))jfetch('/api/tokens/'+encodeURIComponent(el.dataset.rv),{method:'DELETE'}).then(r=>{toast(r.ok?'已吊销':'吊销失败');loadTk()});
  else if(el=x('[data-cp]'))copyText(el.dataset.cp==='t'?issued.token:el.dataset.cp==='m'?JSON.stringify(issued.mcp_config,null,2):issued.worker_command);
  else if(el=x('[data-pv]'))preview(el.dataset.pv);
  else if(el=x('[data-f]'))dl(el.dataset.f,el.dataset.fn);
  else if(el=x('[data-rmf]')){if(confirm('删除这个文件？'))jfetch('/api/artifacts/'+encodeURIComponent(el.dataset.rmf),{method:'DELETE'}).then(r=>{toast(r.ok?'已删除':'删除失败');loadFiles()})}
  else if(el=x('[data-rmatt]')){atts=atts.filter(a=>a.key!==el.dataset.rmatt);renderAtts()}
  else if(el=x('[data-goto]')){[$('srd'),$('fild')].forEach(d=>d.open&&d.close());select(el.dataset.goto)}
  else if(el=x('[data-grp]')){const g=el.dataset.grp;collapsedGroups.has(g)?collapsedGroups.delete(g):collapsedGroups.add(g);localStorage.setItem('agentloom_groups',JSON.stringify([...collapsedGroups]));renderSide()}
  else if(el=x('[data-reset]')){const n=el.dataset.reset;if(confirm(`清空 ${n} 在这个对话里的上下文，下一条消息开启新会话？`))jfetch(`/api/threads/${encodeURIComponent(cur)}/reset_session`,{method:'POST',headers:jh,body:JSON.stringify({agent:n})}).then(r=>toast(r.ok?'已开启新会话':'失败：'+errOf(r)))}
  else if(el=x('[data-me]')){const m=memCache.find(y=>y.id===el.dataset.me);if(m){editingMem=m.id;$('mscope').value=m.scope;$('mtitle').value=m.title;$('mcontent').value=m.content;$('madd').textContent='保存修改';$('mpin').checked=!!m.pinned;$('medit').textContent='正在编辑：'+m.title;$('mcontent').focus()}}
  else if(el=x('[data-tab]')){tab=el.dataset.tab;localStorage.setItem('agentloom_tab',tab);renderSide()}
  else if(el=x('[data-tm]'))tmenuAct(el.dataset.tm);
  else if(x('[data-qnext]')){const l=names().filter(n=>((agents[n]||{}).usage||{}).windows);if(l.length){const i=l.indexOf(quotaAgent());localStorage.setItem('agentloom_quota_agent',l[(i+1)%l.length]);renderQuota()}}
  else if(el=x('[data-mpin]'))memPatch(el.dataset.mpin,{pinned:el.dataset.v==='1'},el.dataset.v==='1'?'已设为核心记忆':'已取消核心');
  else if(el=x('[data-mrestore]'))memPatch(el.dataset.mrestore,{superseded_by:''},'已恢复');
  else if(el=x('[data-md]')){if(confirm('删除这条记忆？'))jfetch('/api/memories/'+encodeURIComponent(el.dataset.md),{method:'DELETE'}).then(()=>loadMems())}
  else if(el=x('[data-wsp]'))wsList(el.dataset.wsp);
  else if(el=x('[data-wsf]'))wsOpen(el.dataset.wsf);
  else if(x('[data-wsins]'))wsInsert();
  else if(x('[data-wsexp]'))wsExport();
  else if(x('[data-wsedit]')){wsState.editing=true;renderWsFile()}
  else if(x('[data-wssave]'))wsSave();
  else if(x('[data-wscancel]')){wsState.editing=false;renderWsFile()}
  else if(el=x('[data-d]'))decide(el);
  else if(el=x('[data-kd]'))setTkKind(el.dataset.kd,el.dataset.kv);
  else if(el=x('.ti'))select(el.dataset.t);
  else if(el=x('.ag[data-n]')){if(e.shiftKey&&canControl())restart(el.dataset.n);else{$('tgt').value=el.dataset.n;$('tgt').onchange()}}
  else if(el=x('[data-q]')){$('in').value=el.dataset.q;autosize();$('in').focus()}
  else if(el=x('.cp')){const r=el.closest('.msg'),m=r&&msgs[+r.dataset.i];if(m)copyText(m.content||'')}});
 $('wsb').onclick=()=>$('wsp').hidden?openWs():($('wsp').hidden=true);$('wsx').onclick=()=>$('wsp').hidden=true;
 $('wsr').onclick=()=>$('wsview').hidden?wsList(wsState.path):wsOpen(wsState.file.path);$('wsback').onclick=()=>wsList(wsState.path);
 $('wsa').onchange=()=>{wsState.agent=$('wsa').value;wsState.path='';wsList('')};
 $('title').onclick=()=>cur&&rename();$('cls').onclick=toggleClosed;$('del').onclick=delThread;
 $('setb').onclick=openSettings;$('setsave').onclick=saveSettings;$('setx').onclick=()=>$('setd').close();
 $('filb').onclick=openFiles;$('filx').onclick=()=>$('fild').close();$('filq').oninput=loadFiles;$('filup').onclick=()=>{$('file').dataset.thread='1';$('file').click()};
 $('pvx').onclick=()=>{$('pvd').close();$('pv').innerHTML=''};$('pvdl').onclick=()=>pvArt&&dl(pvArt.id,pvArt.filename);
 $('mem').onclick=openMem;$('memx').onclick=()=>$('memd').close();$('madd').onclick=saveMem;$('mall').onchange=loadMems;$('mdedupe').onclick=dedupeMems;let mqT=null;$('mq').oninput=()=>{clearTimeout(mqT);mqT=setTimeout(loadMems,250)};
 $('srch').onclick=openSearch;$('srx').onclick=()=>$('srd').close();$('srq').oninput=()=>{clearTimeout(srT);srT=setTimeout(runSearch,300)};
 $('tk').onclick=()=>{$('iss').innerHTML='';$('tkd').showModal();loadTk()};$('tkx').onclick=()=>$('tkd').close();$('mk').onclick=mkTk;
 $('ags').onclick=saveAgentLabel;$('agx').onclick=()=>$('agd').close();$('agsel').onchange=()=>openAgentLabel($('agsel').value);$('nodes').onclick=()=>openAgentLabel();
 $('setbody').addEventListener('input',e=>{if(e.target.matches('.slider input[type=range]'))syncSlider(e.target)});
 $('setbody').addEventListener('change',e=>{if(!e.target.matches('select[data-k=model]'))return;const fs=e.target.closest('fieldset[data-agent]');if(!fs)return;const n=fs.dataset.agent,c=capsOf(n),d=defsOf(n),fld=fs.querySelector('[data-eff-fld]');if(!c||!fld)return;const effs=effortsFor(c,e.target.value,d.model),curE=(fs.querySelector('[data-k=effort]')||{}).value||'';fld.hidden=!effs.length;fld.innerHTML='推理强度'+effortSlider(effs,effs.includes(curE)?curE:'',d.effort)});
 document.addEventListener('contextmenu',e=>{const el=e.target.closest&&e.target.closest('.ag[data-n]');if(el&&canControl()){e.preventDefault();openAgentLabel(el.dataset.n);return}
  const ti=e.target.closest&&e.target.closest('.ti[data-t]');if(ti){e.preventDefault();openTmenu(ti.dataset.t,e.clientX,e.clientY)}});
 document.addEventListener('click',e=>{if(!$('tmenu').hidden&&!e.target.closest('#tmenu'))$('tmenu').hidden=true},true);
 $('qtog').onclick=()=>{localStorage.setItem('agentloom_quota_show',localStorage.getItem('agentloom_quota_show')==='0'?'1':'0');renderQuota()};
 document.querySelectorAll('dialog').forEach(d=>d.addEventListener('click',e=>{if(e.target===d)d.close()}));
 $('th').onclick=()=>{theme={auto:'light',light:'dark',dark:'auto'}[theme];localStorage.setItem('agentloom_theme',theme);applyTheme()};
 $('who').onclick=()=>{$('nm').value=me;$('nmd').showModal();$('nm').select()};
 const saveNm=()=>{const v=$('nm').value.trim();if(v){me=v.slice(0,24);localStorage.setItem('agentloom_sender',me);renderSide()}$('nmd').close()};
 $('nms').onclick=saveNm;$('nmx').onclick=()=>$('nmd').close();$('nm').onkeydown=e=>{if(e.key==='Enter')saveNm()};
 $('ts').oninput=renderSide;
 $('jump').onclick=()=>{$('feed').scrollTop=$('feed').scrollHeight;$('jump').hidden=true};
 $('feed').onscroll=()=>{const f=$('feed');if(f.scrollHeight-f.scrollTop-f.clientHeight<60)$('jump').hidden=true;if(f.scrollTop<80)loadOlder()};
 document.addEventListener('keydown',e=>{if(document.querySelector('dialog[open]'))return;
  const inField=/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName);
  if((!inField||(document.activeElement===$('in')&&!$('in').value))&&/^[123]$/.test(e.key)&&!e.ctrlKey&&!e.metaKey&&!e.altKey){const card=document.querySelector('#feed .live .apr');if(card){const b=card.querySelector(`[data-d="${{1:'allow_once',2:'allow_always',3:'deny'}[e.key]}"]`);if(b){e.preventDefault();decide(b);return}}}
  if((e.metaKey||e.ctrlKey)&&e.shiftKey&&(e.key==='F'||e.key==='f')){e.preventDefault();openSearch()}
  else if((e.metaKey||e.ctrlKey)&&e.key==='k'){e.preventDefault();if(isMobile())$('app').classList.add('open');$('app').classList.remove('collapsed');$('ts').focus()}
  else if(e.key==='Escape'&&workingHere().length){interrupt()}
  else if(e.key==='/'&&!inField){e.preventDefault();$('in').focus()}});
 setInterval(renderSide,60000);
 applyTheme();if(token)login(token);else $('auth').hidden=false}
function decide(el){el.disabled=true;jfetch(`/api/approvals/${encodeURIComponent(el.dataset.id)}/decide`,{method:'POST',headers:jh,body:JSON.stringify({decision:el.dataset.d})}).then(r=>{if(!r.ok){toast('审批失败：'+errOf(r));el.disabled=false}else{const a=apprs.find(y=>y.id===el.dataset.id);if(a)Object.assign(a,r.data.approval);renderDec();scheduleLive();renderSide()}})}
