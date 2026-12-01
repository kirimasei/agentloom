'use strict';
let token=localStorage.getItem('agentloom_token')||'',me=localStorage.getItem('agentloom_sender')||'user',princ=null,ws=null,rt=null,hubcfg={};
let agents={},threads={},cur=null,msgs=[],apprs=[],closed=false,tinfo={},tset={},unread={},fresh=true,pendingNew=false,seq=0,hasMore=false,loadingOlder=false,fileCount=0;
let runs={},atts=[],newSettings={},acI=0,issued=null,pvArt=null,editingMem=null,liveQueued=false;
const openTools=new Set(),exp=new Set();
const $=id=>document.getElementById(id),W=20;
const api=(p,o={})=>fetch(p,{...o,headers:{'X-Token':token,...(o.headers||{})}});
const jh={'Content-Type':'application/json'};
async function jfetch(p,o={}){const r=await api(p,o).catch(()=>null);if(!r)return{ok:false,status:0,data:null};let d=null;try{d=await r.json()}catch(e){}return{ok:r.ok,status:r.status,data:d}}
const errOf=r=>(r&&r.data&&(typeof r.data.detail==='string'?r.data.detail:JSON.stringify(r.data.detail||'')))||('HTTP '+(r?r.status:0));
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const esc=s=>escapeHtml(s==null?'':s);
const clip=(s,n)=>{s=String(s==null?'':s);return s.length>n?s.slice(0,n)+`\n…（共 ${s.length} 字符）`:s};
const hue=n=>{let h=0;for(const c of String(n))h=(h*31+c.charCodeAt(0))%360;return h};
const slot=n=>{const i=Object.keys(agents).sort().indexOf(n);return i<0?hue(n)%12:i};
function prof(n){const m=(agents[n]&&agents[n].meta)||{};const c=/^#[0-9a-f]{6}$/i.test(m.color||'')?m.color:`hsl(${slot(n)*137.508%360} 64% var(--L))`;return{c,region:m.region||m.backend||'远端节点'}}
const getNodeProfile=n=>{const c=prof(n).c;return{color:c,bg:`color-mix(in srgb, ${c} 16%, transparent)`}};
const col=n=>agents[n]?prof(n).c:'var(--ink)';
const toast=t=>{const e=document.createElement('div');e.className='toast';e.textContent=t;$('toasts').append(e);setTimeout(()=>e.remove(),3600)};
const showToast=(k,t)=>toast(t);
const ago=s=>{if(!s)return'';const d=(Date.now()-new Date(s))/1000;return d<45?'刚刚':d<3600?`${~~(d/60)}分钟前`:d<86400?`${~~(d/3600)}小时前`:`${~~(d/86400)}天前`};
const clock=s=>new Date(s||Date.now()).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});
const fmt=n=>n<1024?n+' B':n<1048576?(n/1024).toFixed(1)+' KB':n<1073741824?(n/1048576).toFixed(1)+' MB':(n/1073741824).toFixed(2)+' GB';
const fmtSec=s=>s<60?`${Math.floor(s)} 秒`:s<3600?`${Math.floor(s/60)} 分 ${Math.floor(s%60)} 秒`:`${Math.floor(s/3600)} 小时 ${Math.floor(s%3600/60)} 分`;
const fmtN=n=>n>=1e6?(n/1e6).toFixed(1)+'M':n>=1e3?(n/1e3).toFixed(1)+'k':String(n);
const names=()=>Object.keys(agents).sort((a,b)=>(agents[b].online-agents[a].online)||a.localeCompare(b));
const cols=()=>['you',...names().slice(0,14)];
const mentionsOf=m=>(m.mentions&&m.mentions.length?m.mentions:[...String(m.content||'').matchAll(/@([\w-]+)/g)].map(x=>x[1])).filter(n=>agents[n]);
const capsOf=n=>((agents[n]||{}).meta||{}).adapter_caps||null;
const EFFORT={low:'低',medium:'中',high:'高',xhigh:'超高',max:'最大'};
const effortLabel=e=>EFFORT[e]?`${EFFORT[e]}（${e}）`:e;
function modeLabel(c,id){const m=((c&&c.permission_modes)||[]).find(x=>x.id===id);return m?m.label:id}
const shortModel=m=>String(m||'').replace(/^claude-/,'').replace(/-\d{8}$/,'');
const canControl=()=>!!(princ&&princ.can_control);
const canDecide=a=>!!princ&&(princ.can_control||(princ.allowed_agents||[]).includes('*')||(princ.allowed_agents||[]).includes(a.target_agent));
const PH='输入消息… Enter 发送，Shift+Enter 换行';

/* ── weave gutter ── */
function gut(sender,targets,live){const cs=cols(),w=cs.length>9?14:W,si=Math.max(0,cs.indexOf(agents[sender]?sender:'you'));
 let h=`<div class="g" style="--G:${cs.length*w}px">`;
 cs.forEach((n,i)=>h+=`<i class="th ${i==0||(agents[n]&&agents[n].online)?'on':''}" style="left:${i*w+10}px;--c:${col(n)}"></i>`);
 targets.forEach(t=>{const ti=cs.indexOf(t);if(ti<0||ti===si)return;const a=Math.min(si,ti),b=Math.max(si,ti);
  h+=`<i class="wf" style="left:${a*w+10}px;width:${(b-a)*w}px;--c:${col(sender)};transform-origin:${ti>si?'left':'right'}"></i><i class="tg" style="left:${ti*w+10}px;--c:${col(t)}"></i>`});
 return h+`<b class="dot" style="left:${si*w+10}px;--c:${col(sender)}"></b></div>`}

/* ── tool rendering ── */
function parseInput(x){if(x==null)return{};if(typeof x==='string'){try{const v=JSON.parse(x);return v&&typeof v==='object'?v:{_raw:x}}catch(e){return{_raw:x}}}if(x._truncated)return{_raw:x._truncated};return x}
const toolLabel=n=>{n=String(n||'');const m=n.match(/^mcp__(.+?)__(.+)$/);return m?`${m[2]} · ${m[1]}`:n||'工具'};
function toolSummary(name,i){const n=String(name||'');if(i._raw)return i._raw.slice(0,240);
 if(n==='Bash'||n==='PowerShell')return i.command||'';if(i.file_path)return i.file_path;if(i.notebook_path)return i.notebook_path;
 if(n==='Glob'||n==='Grep')return(i.pattern||'')+(i.path?'  ·  '+i.path:'');if(i.url)return i.url;if(i.query)return i.query;
 if(n==='TodoWrite'&&Array.isArray(i.todos))return i.todos.length+' 项待办';if(i.description)return i.description;if(i.prompt)return i.prompt;
 const v=Object.values(i).find(v=>typeof v==='string');return v||''}
const diffHtml=(a,b)=>`<pre class="del">${esc(clip(a||'',3000))}</pre><pre class="add">${esc(clip(b||'',3000))}</pre>`;
function toolDetail(name,i){const n=String(name||'');if(i._raw)return`<pre>${esc(clip(i._raw,4000))}</pre>`;
 if(n==='Bash'||n==='PowerShell')return`<pre>$ ${esc(i.command||'')}</pre>${i.description?`<div class="note">${esc(i.description)}</div>`:''}`;
 if(n==='Edit')return diffHtml(i.old_string,i.new_string);
 if(n==='MultiEdit'&&Array.isArray(i.edits))return i.edits.map(e=>diffHtml(e.old_string,e.new_string)).join('');
 if(n==='Write')return`<pre>${esc(clip(i.content||'',4000))}</pre>`;
 if(n==='TodoWrite'&&Array.isArray(i.todos))return`<ul class="todo">${i.todos.map(t=>`<li class="${esc(t.status||'')}">${t.status==='completed'?'☑':t.status==='in_progress'?'◐':'☐'} ${esc(t.content||t.activeForm||'')}</li>`).join('')}</ul>`;
 if(n==='Read'||n==='Glob'||n==='Grep')return'';
 return`<pre>${esc(clip(JSON.stringify(i,null,2),4000))}</pre>`}
function toolCard(x){const inp=parseInput(x.input),st=x.status||'done',ic=st==='error'?'✗':st==='done'?'✓':'◐',k=x.id||'';
 return`<details class="tool ${st}${x.parent?' sub':''}" data-k="${esc(k)}"${openTools.has(k)?' open':''}><summary><i class="ic">${ic}</i><b>${esc(toolLabel(x.name))}</b><span>${esc(toolSummary(x.name,inp))}</span></summary><div class="tb">${toolDetail(x.name,inp)}${x.output?`<pre class="out">${esc(clip(x.output,6000))}</pre>`:''}</div></details>`}

/* ── messages ── */
function dur(ms){return ms<1000?ms+' ms':fmtSec(ms/1000)}
function metaHtml(m,i){const x=m.meta;if(!x||typeof x!=='object')return'';const p=[];
 if(x.model)p.push(esc(shortModel(x.model)));if(x.effort)p.push('强度 '+esc(x.effort));if(x.duration_ms)p.push(dur(x.duration_ms));
 const u=x.usage||{};if(u.output_tokens)p.push(fmtN(u.output_tokens)+' 输出 tok');
 if(typeof x.cost_usd==='number')p.push('$'+x.cost_usd.toFixed(x.cost_usd<.1?4:2));
 if(x.unsolicited)p.push('后台任务完成');
 if(x.interrupted)p.push('<span class="err">已中断</span>');else if(x.ok===false)p.push('<span class="err">出错</span>');
 const tl=Array.isArray(x.timeline)?x.timeline:[],tools=tl.filter(t=>t.type==='tool').length;
 if(!p.length&&!tools)return'';
 const open=exp.has('s'+i);
 let h=`<div class="mf">${p.join(' · ')}${tools?` <button type="button" data-steps="${i}">${open?'收起过程':'查看过程'} · ${tools} 次工具调用</button>`:''}</div>`;
 if(tools)h+=`<div class="steps"${open?'':' hidden'}>${tl.map(t=>t.type==='tool'?toolCard({id:'h'+i+'_'+t.id,name:t.name,input:t.input,output:t.output,status:t.ok===false?'error':'done',parent:t.parent}):`<div class="note">${esc(clip(t.text,400))}</div>`).join('')}</div>`;
 return h}
function rowMsg(m,p,i){const s=m.sender||'unknown',same=p&&p.sender===s&&p.role!=='system'&&!p.meta&&(new Date(m.timestamp)-new Date(p.timestamp))<3e5;
 if(m.role==='system'||s==='system')return`<div class="row">${gut('you',[])}<div class="b"><span class="who"><span>${esc(m.content||'')}</span></span></div></div>`;
 return`<article class="row${same?' cont':''}" data-i="${i}" title="${clock(m.timestamp)}">${gut(s,mentionsOf(m))}<div class="b" style="--c:${col(s)}"><div class="who"><b>${esc(s)}</b><span>${clock(m.timestamp)}</span><button class="cp" type="button">复制</button></div><div class="md">${formatContent(m.content||'')}</div>${metaHtml(m,i)}</div></article>`}

/* ── approvals ── */
function aprCard(a,inline){const p=a.payload||{},opts=p.options||['allow_once','deny'],isTool=p.kind==='tool';
 const inp=parseInput(p.input||{}),sum=isTool?toolSummary(p.tool_name,inp):'';
 const title=isTool?`@${a.target_agent} 请求使用 ${toolLabel(p.tool_name)}`:(a.summary||a.action);
 const detail=isTool?(p.tool_name==='Bash'||p.tool_name==='PowerShell'?`<pre>$ ${esc(clip(inp.command||sum,3000))}</pre>`:(toolDetail(p.tool_name,inp)?`<details><summary class="note">查看详情</summary>${toolDetail(p.tool_name,inp)}</details>`:`<small><code>${esc(clip(sum,400))}</code></small>`)):`<small>${esc(a.requester)} 请求执行 <code>${esc(a.action)}</code></small>`;
 const lbl={allow_once:'允许一次',allow_always:'总是允许',deny:'拒绝'};
 const btns=canDecide(a)?opts.map(o=>`<button type="button" class="btn${o==='deny'?' no':o==='allow_always'?' ghost':''} sm" data-d="${o}" data-id="${esc(a.id)}">${lbl[o]||esc(o)}</button>`).join(''):'<small>等待有权限的人审批</small>';
 const where=!inline&&a.thread_id&&a.thread_id!==cur?`<small>对话：${esc((threads[a.thread_id]||{}).topic||a.thread_id)} <button type="button" class="more" data-goto="${esc(a.thread_id)}">前往</button></small>`:'';
 return`<div class="apr"><div class="ad"><strong>${esc(title)}</strong>${p.description&&isTool?`<small>${esc(p.description)}</small>`:''}${p.reason?`<div class="why">⚠ ${esc(p.reason)}</div>`:''}${detail}${where}</div><div class="ab">${btns}</div></div>`}
function inlineApprovalAgents(){return new Set(names().filter(n=>liveFor(n)))}
function renderDec(){const inl=inlineApprovalAgents();
 $('dec').innerHTML=apprs.filter(a=>a.status==='pending'&&!(a.thread_id===cur&&inl.has(a.target_agent))).slice(0,6).map(a=>aprCard(a,false)).join('')}

/* ── live runs ── */
function runFor(agent,tid,rid){let r=runs[agent];if(!r||r.thread_id!==tid||(rid&&r.run_id&&r.run_id!==rid)){r=runs[agent]={agent,thread_id:tid,run_id:rid||'',items:[],started:Date.now()}}if(rid&&!r.run_id)r.run_id=rid;return r}
const findTool=(r,id)=>r.items.find(x=>x.t==='tool'&&x.id===id);
function applyEvent(agent,tid,rid,ev){const r=runFor(agent,tid,rid),it=r.items,last=it[it.length-1];
 switch(ev.kind){
  case'text':if(last&&last.t==='text')last.v+=ev.delta||'';else it.push({t:'text',v:ev.delta||''});break;
  case'thinking_start':it.push({t:'think',v:'',k:'think_'+rid+'_'+it.length});break;
  case'thinking':if(last&&last.t==='think')last.v+=ev.delta||'';else it.push({t:'think',v:ev.delta||'',k:'think_'+rid+'_'+it.length});break;
  case'tool_pending':if(!findTool(r,ev.id))it.push({t:'tool',id:ev.id,name:ev.name,status:'pending'});break;
  case'tool_start':{let x=findTool(r,ev.id);if(!x){x={t:'tool',id:ev.id};it.push(x)}Object.assign(x,{name:ev.name||x.name,input:ev.input,status:'running',parent:ev.parent});break}
  case'tool_end':{let x=findTool(r,ev.id);if(!x){x={t:'tool',id:ev.id,name:ev.name};it.push(x)}x.status=ev.is_error?'error':'done';x.output=ev.output;break}
  case'notice':it.push({t:'note',v:ev.text||''});break;
  case'session':r.session=ev;break;
  case'result':r.done=true;break}
 if(it.length>500)it.splice(0,it.length-500);
 if(tid===cur)scheduleLive()}
function liveFor(n){const a=agents[n];const w=a&&a.online?a.working:null;const r=runs[n];return(w&&w.thread_id===cur&&cur)||(r&&r.thread_id===cur&&cur&&!r.finished)}
function itemHtml(x,i,r){if(x.t==='text')return`<div class="md${i===r.items.length-1&&!r.done?' cursor':''}">${formatContent(x.v)}</div>`;
 if(x.t==='think')return`<details class="think" data-k="${esc(x.k)}"${openTools.has(x.k)?' open':''}><summary>思考过程${x.v?` · ${fmtN(x.v.length)} 字`:''}</summary><pre>${esc(x.v)}</pre></details>`;
 if(x.t==='tool')return toolCard(x);if(x.t==='note')return`<div class="note">· ${esc(x.v)}</div>`;return''}
function liveCard(n){const a=agents[n]||{},w=(a.online&&a.working)||{},r=runs[n]&&runs[n].thread_id===cur?runs[n]:null;
 const started=r?r.started:(Date.parse(w.started_at||'')||Date.now());const el=Math.max(0,(Date.now()-started)/1000);
 const running=r&&[...r.items].reverse().find(x=>x.t==='tool'&&(x.status==='running'||x.status==='pending'));
 const pend=apprs.filter(p=>p.status==='pending'&&p.thread_id===cur&&p.target_agent===n);
 const st=w.state==='queued'?'排队中':pend.length?'等待你的审批':running?`正在运行 ${toolLabel(running.name)}`:(w.tool&&w.tool.name?`正在运行 ${toolLabel(w.tool.name)}`:'正在思考');
 let body=r?r.items.map((x,i)=>itemHtml(x,i,r)).join(''):(w.preview?`<div class="md cursor">${formatContent(w.preview)}</div>`:'');
 return`<div class="row live" data-agent="${esc(n)}">${gut(n,[],1)}<div class="b" style="--c:${col(n)}"><div class="who livebar"><b>${esc(n)}</b><span>${st} · ${fmtSec(el)}</span><button type="button" class="btn no sm stop" data-stop="${esc(n)}">停止</button></div>${body}${pend.map(p=>aprCard(p,true)).join('')}</div></div>`}
function scheduleLive(){if(liveQueued)return;liveQueued=true;requestAnimationFrame(()=>{liveQueued=false;renderLive()})}
function renderLive(){const f=$('feed'),near=f.scrollHeight-f.scrollTop-f.clientHeight<160;f.querySelectorAll('.live').forEach(e=>e.remove());
 if(cur)names().filter(liveFor).forEach(n=>f.insertAdjacentHTML('beforeend',liveCard(n)));
 if(near)f.scrollTop=f.scrollHeight;renderStop()}
setInterval(()=>{if(cur&&names().some(liveFor))scheduleLive()},1000);

/* ── rail / roster / header ── */
const plain=t=>String(t||'').replace(/```[\s\S]*?```/g,'[代码块]').replace(/[`*#>_]/g,'').replace(/\s+/g,' ').trim();
function weave(t){const ps=(t.participants||[]).filter(p=>agents[p]).slice(0,6),ls=t.last_message&&t.last_message.sender;
 return`<svg class="wv" width="52" height="28" aria-hidden="true">${ps.map((p,i)=>`<line x1="${i*8+4}" x2="${i*8+4}" y1="0" y2="28" style="stroke:${col(p)}"/>`).join('')}${ps.includes(ls)?`<circle cx="${ps.indexOf(ls)*8+4}" cy="14" r="3.6" style="fill:${col(ls)}"/>`:''}</svg>`}
function renderRail(){const q=$('ts').value.trim().toLowerCase();
 const l=Object.values(threads).sort((a,b)=>(b.last_activity||'').localeCompare(a.last_activity||'')).filter(t=>!q||`${t.topic||''} ${(t.participants||[]).join(' ')} ${(t.last_message&&t.last_message.preview)||''}`.toLowerCase().includes(q));
 $('tl').innerHTML=l.map(t=>{const u=unread[t.id],w=Object.values(agents).some(a=>a.online&&a.working&&a.working.thread_id===t.id),lm=t.last_message,ap=apprs.some(a=>a.status==='pending'&&a.thread_id===t.id);
  return`<button type="button" class="ti ${t.id===cur?'on':''}" data-t="${esc(t.id)}">${weave(t)}<span class="tx"><b>${esc(t.topic||t.id)}</b><small>${lm?esc(lm.sender+': '+plain(lm.preview)):'暂无消息'}</small></span><span class="mt">${ago(t.last_activity)}${ap?'<i class="ap" title="待审批">!</i>':u?`<i class="un">${u}</i>`:w?'<i class="wk" title="执行中"></i>':t.is_closed?'<em>已关闭</em>':''}</span></button>`}).join('')||`<p class="hint" style="padding:10px">${q?'没有匹配的对话':'暂无对话，发送消息即可创建'}</p>`;
 $('tk').hidden=!canControl();$('who').textContent=me}
function usageText(a){const w=a&&a.usage&&a.usage.windows;if(!w)return'';const p=[];if(w.five_hour&&w.five_hour.utilization!=null)p.push('5h '+Math.round(w.five_hour.utilization*100)+'%');if(w.seven_day&&w.seven_day.utilization!=null)p.push('7d '+Math.round(w.seven_day.utilization*100)+'%');return p.join(' ')}
function renderRoster(){$('roster').innerHTML=names().map(n=>{const a=agents[n],u=usageText(a);return`<button type="button" class="chip ${a.online?'':'off'}" data-n="${esc(n)}" style="--c:${col(n)}" title="${esc(prof(n).region)}${u?' · 额度 '+esc(u):''}"><i></i>${esc(n)}${a.online&&a.working?` <small>${a.working.state==='queued'?'排队':'执行中'}</small>`:''}${u?` <small>${esc(u)}</small>`:''}</button>`}).join('')||'<span class="who"><span>等待节点接入…</span></span>';
 const on=names().filter(n=>agents[n].online).length;$('conn').textContent=ws&&ws.readyState===1?`在线 ${on}/${names().length}`:(ws&&ws.readyState===0?'连接中…':'重连中…');renderTargets()}
function subline(){const c=tinfo.message_count!=null?tinfo.message_count:msgs.length;const r=tinfo.max_rounds?`第 ${tinfo.round_count}/${tinfo.max_rounds} 轮`:'';
 $('sub').textContent=cur?[`${c} 条消息`,r,fileCount?`${fileCount} 个文件`:''].filter(Boolean).join(' · '):'选择或新建一个对话';
 document.title=cur?$('title').textContent+' | AgentLoom':'AgentLoom'}
function head(){subline();$('acts').hidden=!cur;$('cls').textContent=closed?'重开':'关闭';$('filb').textContent=fileCount?`文件 (${fileCount})`:'文件';$('in').disabled=!!(cur&&closed);$('in').placeholder=cur&&closed?'当前对话已关闭，重开后可继续发送。':PH;renderCfgSum()}
function render(){head();renderRoster();renderRail();renderDec();if(!cur||!msgs.length)renderFeed();else renderLive()}

/* ── feed ── */
function renderFeed(force){const f=$('feed'),near=f.scrollHeight-f.scrollTop-f.clientHeight<100;let h='';
 if(!cur){const q=[],on=names().filter(n=>agents[n].online);
  if(on.length>1)q.push([`全节点巡检 (${on.length})`,on.map(n=>'@'+n).join(' ')+' 请各自报告当前主机名、负载与可用磁盘空间（不要@其他人）。']);
  on.slice(0,3).forEach(n=>q.push([`检查 ${n}`,`@${n} 请检查当前服务状态、资源占用及最近日志。`]));
  if(!names().length)h=`<div class="intro"><h2>接入你的第一个节点</h2><p>节点是运行 AgentLoom Worker 的主机。先签发 worker 凭证，再在目标主机上启动 Worker（Claude Code 推荐 <code class="inline-code">--adapter claude</code>）。</p>${canControl()?'<p style="margin-top:14px"><button type="button" class="btn" data-opentk>签发 Worker 凭证</button></p>':'<p class="hint">请联系管理员签发 Worker 凭证。</p>'}</div>`;
  else h=`<div class="intro"><h2>新对话</h2><p>在下方选择发给谁，直接输入即可；也可以用 @节点 同时派给多个节点。可以拖入文件、粘贴截图。</p></div>`+
   names().map(n=>{const a=agents[n],u=usageText(a);return`<div class="row node" data-n="${esc(n)}">${gut(n,[])}<div class="b" style="--c:${col(n)}"><div class="who"><b>${esc(n)}</b><span>${a.online?(a.working?'执行中':'在线'):'离线'}${u?' · '+esc(u):''}</span>${canControl()?`<button type="button" class="btn ghost sm cp" data-rs="${esc(n)}" ${a.online?'':'disabled'}>重启</button>`:''}</div><p>${esc(prof(n).region)} · ${a.total_replies??0} 次回复${capsOf(n)?' · 支持会话设置':''}</p></div></div>`}).join('')+
   `<div class="qt">${q.map(x=>`<button type="button" class="chip" data-q="${esc(x[1])}" style="--c:var(--ink)">${esc(x[0])}</button>`).join('')}</div>`}
 else h=(hasMore?'<p class="hint" style="text-align:center;padding:6px">向上滚动加载更早的消息</p>':'')+msgs.map((m,i)=>rowMsg(m,msgs[i-1],i)).join('');
 const fresh0=fresh;f.className=fresh?'first':'';f.innerHTML=h;fresh=false;if(!fresh0){const r=f.querySelectorAll('article.row');if(r.length)r[r.length-1].classList.add('nw')}
 f.querySelectorAll('article .md').forEach(e=>{if(e.scrollHeight>560){const i=e.closest('.row').dataset.i,b=document.createElement('button');b.type='button';b.className='more';if(!exp.has(i))e.classList.add('clip');b.textContent=exp.has(i)?'收起':'展开全文';b.onclick=()=>{const c=e.classList.toggle('clip');c?exp.delete(i):exp.add(i);b.textContent=c?'展开全文':'收起'};e.after(b)}});
 renderLive();if(force||near){f.scrollTop=f.scrollHeight;$('jump').hidden=true}else if(cur)$('jump').hidden=false}
async function loadOlder(){if(!cur||!hasMore||loadingOlder||!msgs.length)return;loadingOlder=true;const f=$('feed'),h0=f.scrollHeight,my=seq;
 const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}?limit=100&before=${encodeURIComponent(msgs[0].id)}`);
 if(my===seq&&r.ok){msgs=[...(r.data.messages||[]),...msgs];hasMore=!!r.data.has_more;renderFeed();f.scrollTop=f.scrollHeight-h0}loadingOlder=false}

async function select(id){const my=++seq;cur=id;unread[id]=0;pendingNew=false;msgs=[];tinfo={};tset={};$('app').classList.remove('open');renderRail();$('feed').innerHTML='<p class="intro hint">正在加载对话…</p>';
 const r=await jfetch('/api/threads/'+encodeURIComponent(id)+'?limit=150');if(my!==seq)return;if(!r.ok){toast('加载对话失败：'+errOf(r));return}const d=r.data;
 msgs=d.messages||[];hasMore=!!d.has_more;tinfo=d;tset=d.settings||{};fileCount=(d.artifacts||[]).length;closed=!!d.is_closed;$('title').textContent=d.topic||id;fresh=true;head();renderTargets();renderDec();renderFeed(true)}
function home(){cur=null;msgs=[];tinfo={};tset={};fileCount=0;closed=false;hasMore=false;seq++;$('title').textContent='新对话';$('app').classList.remove('open');fresh=true;head();renderRail();renderTargets();renderDec();renderFeed()}

/* ── composer ── */
function defaultTarget(){if(cur){const saved=localStorage.getItem('agentloom_tgt_'+cur);if(saved!==null)return saved;for(let i=msgs.length-1;i>=0;i--){if(agents[msgs[i].sender])return msgs[i].sender}
  const p=(threads[cur]||{}).participants||[];const a=p.find(x=>agents[x]);if(a)return a}
 const g=localStorage.getItem('agentloom_tgt');if(g&&agents[g])return g;const on=names().filter(n=>agents[n].online);return on.find(capsOf)||on[0]||''}
const tgtAgent=()=>$('tgt').value;
function renderTargets(){const s=$('tgt'),v=s.dataset.ready?s.value:defaultTarget(),list=names();
 s.innerHTML=`<option value="">（用 @ 指定）</option>`+list.map(n=>`<option value="${esc(n)}">${esc(n)}${agents[n].online?'':'（离线）'}</option>`).join('');
 s.value=list.includes(v)?v:'';s.dataset.ready='';renderCfgSum()}
function renderCfgSum(){const n=tgtAgent(),c=capsOf(n);if(!n||!c){$('cfgsum').textContent='';$('setb2').hidden=!c;return}$('setb2').hidden=false;
 const s=(cur?tset[n]:newSettings[n])||{},d=c.defaults||{};const m=s.model||d.model||'默认模型',e=s.effort||d.effort,pm=s.permission_mode||d.permission_mode;
 $('cfgsum').textContent=[shortModel(m),e?'强度 '+e:'',pm?modeLabel(c,pm):'',s.cwd?'📁 '+s.cwd:''].filter(Boolean).join(' · ')}
function renderAtts(){$('atts').innerHTML=atts.map(a=>`<span class="att ${a.status}" title="${esc(a.err||a.name)}"><span>${esc(a.name)}</span><small>${a.status==='uploading'?Math.floor(100*a.done/Math.max(1,a.size))+'%':a.status==='error'?'失败':fmt(a.size)}</small><button type="button" data-rmatt="${a.key}" aria-label="移除">×</button>${a.status==='uploading'?`<i class="bar" style="width:${Math.floor(100*a.done/Math.max(1,a.size))}%"></i>`:''}</span>`).join('')}
function renderStop(){$('stop').hidden=!(cur&&names().some(n=>{const a=agents[n];return a&&a.online&&a.working&&a.working.thread_id===cur}))}
function send(){const i=$('in');let t=i.value.trim();const ready=atts.filter(a=>a.status==='done');
 if(atts.some(a=>a.status==='uploading'))return toast('附件仍在上传，请稍候');
 if(!t&&!ready.length)return;if(!ws||ws.readyState!==1)return toast('尚未连接到 Hub');
 const tg=tgtAgent();const hasMention=[...t.matchAll(/(?:^|[^\w.-])@([\w-]+)/g)].some(m=>agents[m[1]]);
 if(!hasMention&&tg)t=`@${tg} `+t;
 if(ready.length)t+=(t?'\n\n':'')+ready.map(a=>`[附件] ${a.art.filename} (${fmt(a.art.size_bytes)}, ${a.art.id})`).join('\n');
 const msg={type:'message',sender:me,content:t,thread_id:cur};
 if(!cur){pendingNew=true;const s={};for(const[k,v]of Object.entries(newSettings))if(v&&Object.keys(v).length)s[k]=v;if(Object.keys(s).length)msg.settings=s}
 ws.send(JSON.stringify(msg));if(tg){localStorage.setItem('agentloom_tgt',tg)}
 i.value='';i.style.height='auto';atts=[];renderAtts()}
function mention(n){const i=$('in');i.value+=(i.value&&!i.value.endsWith(' ')?' ':'')+'@'+n+' ';i.focus()}
async function interrupt(agent){if(!cur)return;const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/interrupt`,{method:'POST',headers:jh,body:JSON.stringify({agent:agent||null})});toast(r.ok&&r.data.agents&&r.data.agents.length?'已请求停止':'没有正在执行的任务')}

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
 case'agents_update':agents=m.agents||{};render();break;
 case'agent_status':{if(!m.agent)break;const a=agents[m.agent]=agents[m.agent]||{online:true,meta:{}};
  if(m.state==='working'||m.state==='queued'){const prev=a.working||{};a.working={...(prev.thread_id===m.thread_id?prev:{}),thread_id:m.thread_id,state:m.state,run_id:m.run_id||prev.run_id,started_at:prev.thread_id===m.thread_id&&prev.started_at?prev.started_at:m.timestamp}}
  else{a.working=null;if(m.state==='error')toast(m.agent+' 执行失败');const r=runs[m.agent];if(r)setTimeout(()=>{if(runs[m.agent]===r){r.finished=true;scheduleLive()}},4000)}
  renderRoster();renderRail();if(m.thread_id===cur||!m.thread_id)scheduleLive();break}
 case'run_event':if(m.agent&&m.event)applyEvent(m.agent,m.thread_id,m.run_id,m.event);break;
 case'agent_stream':if(m.agent&&m.delta&&!(runs[m.agent]&&runs[m.agent].run_id))applyEvent(m.agent,m.thread_id,'',{kind:'text',delta:m.delta});break;
 case'agent_usage':if(agents[m.agent]){agents[m.agent].usage=m.usage;renderRoster()}break;
 case'thread_update':if(m.thread){threads[m.thread.id]=m.thread;renderRail();if(m.thread.id===cur){if(document.activeElement.id!=='ti2')$('title').textContent=m.thread.topic||cur;closed=!!m.thread.is_closed;tinfo={...tinfo,...m.thread};head()}}break;
 case'thread_settings':if(m.thread_id===cur){tset[m.agent]=m.settings||{};renderCfgSum()}break;
 case'thread_deleted':delete threads[m.thread_id];if(cur===m.thread_id)home();else renderRail();break;
 case'approval_created':case'approval_updated':{const a=m.approval;if(!a)break;const i=apprs.findIndex(x=>x.id===a.id);i>=0?apprs[i]=a:apprs.unshift(a);
  if(m.type==='approval_created'&&canDecide(a)){toast('待审批：'+(a.summary||a.action));notify('AgentLoom 需要你的审批',a.summary||a.action)}renderDec();renderRail();scheduleLive();break}
 case'broadcast':{if(m.sender&&m.sender!=='system'&&agents[m.sender]){const r=runs[m.sender];if(r&&r.thread_id===m.thread_id)delete runs[m.sender]}
  if(!cur&&m.thread_id&&pendingNew&&m.sender===me){cur=m.thread_id;pendingNew=false;msgs=[];tset={...newSettings};newSettings={};$('title').textContent=(m.content||'').replace(/^@[\w-]+\s*/,'').slice(0,60);if($('tgt').value)localStorage.setItem('agentloom_tgt_'+cur,$('tgt').value);head()}
  if(m.thread_id&&m.thread_id!==cur){unread[m.thread_id]=(unread[m.thread_id]||0)+1;renderRail();if(m.role==='agent')notify('@'+m.sender+' 回复了',plain(m.content).slice(0,120));break}
  if(!cur)break;msgs.push(m);if(m.role==='agent'&&document.hidden)notify('@'+m.sender+' 回复了',plain(m.content).slice(0,120));renderFeed(m.sender===me);head();break}
 case'artifact_added':{const a=m.artifact;if(a&&a.thread_id&&a.thread_id===cur){fileCount++;head()}if($('fild').open)loadFiles();break}
 case'artifact_deleted':if(m.thread_id===cur&&fileCount>0){fileCount--;head()}break;
 case'memory_updated':case'memory_deleted':if($('memd').open)loadMems();break;
 case'error':toast(m.error||'连接异常');if(/token|secret/i.test(m.error||''))logout()}}
function connect(){clearTimeout(rt);ws&&ws.close();ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws');renderRoster();
 ws.onopen=()=>{ws.send(JSON.stringify({type:'register',agent_name:'web-ui-'+Math.random().toString(36).slice(2,8),role:'human',token}));loadAll()};
 ws.onmessage=e=>onMsg(JSON.parse(e.data));
 ws.onclose=()=>{renderRoster();if(token)rt=setTimeout(connect,3000)}}
setInterval(()=>{if(ws&&ws.readyState===1)ws.send(JSON.stringify({type:'heartbeat'}))},30000);
async function loadAll(){const [t,a,ag,c]=await Promise.all([jfetch('/api/threads'),jfetch('/api/approvals?status=pending'),jfetch('/api/agents'),jfetch('/api/config')]);
 if(ag.ok)agents=ag.data;if(t.ok)threads=t.data;if(a.ok)apprs=a.data.approvals||[];if(c.ok)hubcfg=c.data;render();if(cur&&!msgs.length)select(cur);else if(!cur)renderFeed()}
async function login(t){const r=await fetch('/api/auth/whoami',{headers:{'X-Token':t}}).catch(()=>null);
 if(!r||!r.ok){$('auth').hidden=false;$('autherr').textContent=r&&r.status===429?'尝试次数过多，请稍后再试。':'Token 无效或无权访问，请检查或联系管理员。';localStorage.removeItem('agentloom_token');return}
 token=t;localStorage.setItem('agentloom_token',t);princ=await r.json();if(!localStorage.getItem('agentloom_sender')&&princ.name&&princ.name!=='admin')me=princ.name;
 $('auth').hidden=true;connect();home()}
function logout(){localStorage.removeItem('agentloom_token');token='';clearTimeout(rt);ws&&ws.close();ws=null;$('auth').hidden=false}

/* ── settings dialog ── */
async function openSettings(){let data={settings:{},agent_caps:{}};
 if(cur){const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/settings`);if(r.ok)data=r.data}
 else{data.settings=JSON.parse(JSON.stringify(newSettings));data.agent_caps=Object.fromEntries(names().filter(capsOf).map(n=>[n,capsOf(n)]))}
 const caps=data.agent_caps||{},tg=tgtAgent();const list=Object.keys(caps).sort((a,b)=>(b===tg)-(a===tg)||a.localeCompare(b));
 $('sethint').textContent=cur?'每个对话可以单独设置；模型与权限立即生效，推理强度、工作目录和附加提示会在下一条消息时以同一会话重启生效。':'新对话的设置会随第一条消息一起生效。';
 $('setbody').innerHTML=list.map(n=>{const c=caps[n]||{},s=(data.settings||{})[n]||{},d=c.defaults||{};
  const sel=(k,opts)=>`<select data-k="${k}">${opts.map(o=>`<option value="${esc(o.id)}"${String(s[k]||'')===String(o.id)?' selected':''}>${esc(o.label)}</option>`).join('')}</select>`;
  const models=[{id:'',label:'默认'+(d.model?`（${d.model}）`:'')},...(c.models||[]).filter(m=>m.id)];if(s.model&&!models.some(m=>m.id===s.model))models.push({id:s.model,label:s.model});
  const efforts=[{id:'',label:'默认'+(d.effort?`（${d.effort}）`:'')},...(c.efforts||[]).map(e=>({id:e,label:effortLabel(e)}))];
  const modes=[{id:'',label:'默认'+(d.permission_mode?`（${modeLabel(c,d.permission_mode)}）`:'')},...(c.permission_modes||[])];
  return`<fieldset data-agent="${esc(n)}"><legend style="color:${col(n)}">@${esc(n)}</legend><div class="grid4"><label class="fld">模型${sel('model',models)}</label><label class="fld">推理强度${sel('effort',efforts)}</label><label class="fld">权限模式${sel('permission_mode',modes)}</label><label class="fld">工作目录<input data-k="cwd" value="${esc(s.cwd||'')}" placeholder="${esc(d.cwd||'~')}"></label></div>
  <div class="ctl"><label class="fld" style="flex:1">附加系统提示（可选）<input data-k="system_prompt" value="${esc(s.system_prompt||'')}"></label>${cur?`<button type="button" class="btn ghost sm" data-reset="${esc(n)}" style="align-self:flex-end">新会话（清空上下文）</button>`:''}</div></fieldset>`}).join('')||'<p class="hint">没有支持会话设置的节点（需要 v0.4 Worker，例如 <code class="inline-code">--adapter claude</code>）。</p>';
 $('proj').value=((data.settings||{})['']||{}).project||'';$('setd').showModal()}
async function saveSettings(){const all={};document.querySelectorAll('#setbody fieldset').forEach(fs=>{const s={};fs.querySelectorAll('[data-k]').forEach(el=>{s[el.dataset.k]=el.value.trim()});all[fs.dataset.agent]=s});const proj=$('proj').value.trim();
 if(!cur){newSettings={...all,'':{project:proj}};$('setd').close();renderCfgSum();toast('设置将在发送第一条消息时生效');return}
 let ok=true;for(const[a,s]of Object.entries(all)){const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/settings`,{method:'PUT',headers:jh,body:JSON.stringify({agent:a,settings:s})});if(r.ok)tset[a]=r.data.settings;else ok=false}
 const r=await jfetch(`/api/threads/${encodeURIComponent(cur)}/settings`,{method:'PUT',headers:jh,body:JSON.stringify({agent:'',settings:{project:proj}})});if(!r.ok)ok=false;
 $('setd').close();renderCfgSum();toast(ok?'设置已保存':'部分设置保存失败')}

/* ── files dialog ── */
async function loadFiles(){const r=await jfetch('/api/artifacts'+(cur?'?thread_id='+encodeURIComponent(cur):''));const l=(r.data&&r.data.artifacts)||[],q=$('filq').value.trim().toLowerCase();
 if(cur){fileCount=l.length;head()}
 $('filhint').textContent=cur?'当前对话里的所有文件。Agent 会自动下载最近的文件；也可以在消息里写文件 id 让它取用。':'你可以看到的全部文件。';
 $('fillist').innerHTML=l.filter(a=>!q||a.filename.toLowerCase().includes(q)).map(a=>`<div class="li"><div class="lx"><b>${esc(a.filename)}</b><small>${fmt(a.size_bytes)} · ${esc(a.uploader)} · ${ago(a.created_at)} · ${esc(a.id)}</small></div><button type="button" class="btn ghost sm" data-pv="${esc(a.id)}">预览</button><button type="button" class="btn ghost sm" data-f="${esc(a.id)}" data-fn="${esc(a.filename)}">下载</button><button type="button" class="btn no sm" data-rmf="${esc(a.id)}">删除</button></div>`).join('')||'<p class="hint">暂无文件，可直接拖拽文件到对话里上传。</p>'}
async function preview(id){const r0=await jfetch('/api/artifacts/'+encodeURIComponent(id));if(!r0.ok)return toast('无法读取文件信息');const meta=r0.data;pvArt=meta;$('pvh').textContent=meta.filename;const box=$('pv');box.innerHTML='<p class="hint">加载中…</p>';$('pvd').showModal();
 const t=(meta.content_type||'').split(';')[0].toLowerCase(),media=/^(image\/(png|jpe?g|gif|webp|bmp)|video\/(mp4|webm)|audio\/(mpeg|wav))$/.test(t);
 if(media){if(meta.size_bytes>200*1024*1024){box.innerHTML='<p class="hint">文件过大，请下载查看。</p>';return}const r=await api(`/api/artifacts/${encodeURIComponent(id)}/download?inline=1`);if(!r.ok){box.textContent='预览失败';return}const u=URL.createObjectURL(await r.blob());box.innerHTML=/^image/.test(t)?`<img src="${u}" alt="">`:/^video/.test(t)?`<video src="${u}" controls></video>`:`<audio src="${u}" controls></audio>`;return}
 const r=await api(`/api/artifacts/${encodeURIComponent(id)}/download?inline=1`,{headers:{Range:'bytes=0-524287'}});if(!r.ok){box.textContent='预览失败';return}
 const buf=new Uint8Array(await r.arrayBuffer());if(buf.slice(0,4000).some(b=>b===0)){box.innerHTML='<p class="hint">二进制文件，暂不支持预览，请下载。</p>';return}
 const txt=new TextDecoder().decode(buf);box.innerHTML=(/\.md$/i.test(meta.filename)?`<div class="md">${formatContent(txt)}</div>`:`<pre>${esc(txt)}</pre>`)+(meta.size_bytes>524288?'<p class="hint">仅显示前 512 KB。</p>':'')}
async function dl(id,name){toast('开始下载 '+(name||id));const r=await api(`/api/artifacts/${encodeURIComponent(id)}/download`).catch(()=>null);if(!r||!r.ok)return toast('下载失败');const u=URL.createObjectURL(await r.blob()),a=document.createElement('a');a.href=u;a.download=name||id;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(u),8000)}

/* ── memory dialog ── */
let memCache=[];
async function loadMems(){const q=$('mq').value.trim();const r=await jfetch('/api/memories'+(q?'?q='+encodeURIComponent(q):''));memCache=(r.data&&r.data.memories)||[];
 $('mlist').innerHTML=memCache.map(m=>`<div class="li"><div class="lx"><b><span class="badge">${esc(m.scope)}</span>${esc(m.title)}</b><p>${esc(m.content)}</p><small>${esc(m.created_by)} · ${ago(m.updated_at)}</small></div><button type="button" class="btn ghost sm" data-me="${esc(m.id)}">编辑</button><button type="button" class="btn no sm" data-md="${esc(m.id)}">删除</button></div>`).join('')||`<p class="hint">${q?'没有匹配的记忆':'还没有记忆。'}</p>`}
async function saveMem(){const body={scope:$('mscope').value.trim()||'global',title:$('mtitle').value.trim(),content:$('mcontent').value.trim()};if(!body.content)return toast('请填写内容');
 const r=editingMem?await jfetch('/api/memories/'+encodeURIComponent(editingMem),{method:'PATCH',headers:jh,body:JSON.stringify(body)}):await jfetch('/api/memories',{method:'POST',headers:jh,body:JSON.stringify(body)});
 if(!r.ok)return toast('保存失败：'+errOf(r));editingMem=null;$('medit').textContent='';$('madd').textContent='添加记忆';$('mtitle').value='';$('mcontent').value='';loadMems()}

/* ── search dialog ── */
let srT=null;
async function runSearch(){const q=$('srq').value.trim();if(q.length<2){$('srlist').innerHTML='';return}const r=await jfetch('/api/search?q='+encodeURIComponent(q));const l=(r.data&&r.data.results)||[];
 $('srlist').innerHTML=l.map(x=>`<div class="li"><div class="lx"><b>${esc(x.topic||x.thread_id)}</b><p>${esc(x.sender)}：${esc(x.content)}</p><small>${ago(x.timestamp)}</small></div><button type="button" class="btn ghost sm" data-goto="${esc(x.thread_id)}">打开</button></div>`).join('')||'<p class="hint">没有找到</p>'}

/* ── tokens ── */
async function loadTk(){const r=await jfetch('/api/tokens'),b=$('tkl');if(!r.ok){b.textContent='无权查看凭证列表。';return}
 const l=r.data.tokens||[];b.innerHTML=l.map(t=>`<div class="tk"><div><b>${esc(t.name)}</b> ${esc(t.role)}${t.revoked?' (已吊销)':''}<small>${esc(t.token_prefix)} 节点: ${esc((t.allowed_agents||['*']).join(','))}</small></div>${t.revoked?'':`<button type="button" class="btn no sm" data-rv="${esc(t.id)}">吊销</button>`}</div>`).join('')||'<p class="hint">暂无子凭证。</p>'}
async function mkTk(){const name=$('tn').value.trim(),al=$('ta').value.split(',').map(x=>x.trim()).filter(Boolean);if(!name)return toast('请填写凭证名称');
 const r=await jfetch('/api/tokens',{method:'POST',headers:jh,body:JSON.stringify({name,role:$('tr').value,allowed_agents:al.length?al:['*']})});if(!r.ok)return toast(errOf(r)||'签发失败');const d=r.data;
 issued=d;$('tn').value='';$('iss').innerHTML=`<div class="issued">${esc(d.token)}</div><p class="hint">仅展示这一次，请立即保存。</p><button type="button" class="btn sm" data-cp="t">复制 Token</button> ${d.mcp_config?'<button type="button" class="btn ghost sm" data-cp="m">复制 MCP 配置</button>':d.worker_command?'<button type="button" class="btn ghost sm" data-cp="w">复制 Worker 命令</button>':''}`;loadTk()}

/* ── misc actions ── */
async function restart(n){const r=await jfetch(`/api/agents/${encodeURIComponent(n)}/control`,{method:'POST',headers:jh,body:JSON.stringify({action:'restart'})});toast(r.ok?'已向 '+n+' 发送重启指令':n+' 重启失败')}
async function toggleClosed(){const a=closed?'reopen':'close',r=await jfetch(`/api/thread/${encodeURIComponent(cur)}/${a}`,{method:'POST'});if(r.ok){closed=!closed;head()}else toast((a==='close'?'关闭':'重开')+'失败')}
async function delThread(){if(!cur||!confirm('删除这个对话及其所有消息和文件？此操作不可撤销。'))return;const r=await jfetch('/api/threads/'+encodeURIComponent(cur),{method:'DELETE'});if(r.ok){delete threads[cur];home();toast('已删除')}else toast('删除失败：'+errOf(r))}
function rename(){const t=$('title'),prev=t.textContent,i=document.createElement('input');i.id='ti2';i.value=prev;i.setAttribute('aria-label','对话名称');i.style.cssText='font:inherit;width:100%;background:none;border:0;border-bottom:2px solid var(--ink);color:inherit;outline:0';t.replaceChildren(i);i.focus();i.select();let done=0;
 const fin=async ok=>{if(done)return;done=1;const v=i.value.trim();t.textContent=ok&&v?v:prev;if(ok&&v&&v!==prev){const r=await jfetch('/api/threads/'+encodeURIComponent(cur),{method:'PATCH',headers:jh,body:JSON.stringify({topic:v})});if(!r.ok){t.textContent=prev;toast('重命名失败')}}};
 i.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();fin(1)}if(e.key==='Escape')fin(0)};i.onblur=()=>fin(1)}
function acUpdate(){const i=$('in'),m=i.value.slice(0,i.selectionStart).match(/(?:^|\s)@([\w-]*)$/),box=$('ac');if(!m){box.hidden=true;return}
 const l=names().filter(n=>n.toLowerCase().includes(m[1].toLowerCase()));if(!l.length){box.hidden=true;return}
 acI=Math.min(acI,l.length-1);box.hidden=false;box.innerHTML=l.map((n,k)=>`<button type="button" class="${k===acI?'on':''}" data-a="${esc(n)}"><span class="chip" style="--c:${col(n)};border:0;padding:0"><i></i></span>${esc(n)}<small>${agents[n].online?'在线':'离线'}</small></button>`).join('')}
function acPick(n){const i=$('in'),p=i.selectionStart,b=i.value.slice(0,p).replace(/@[\w-]*$/,'@'+n+' ');i.value=b+i.value.slice(p);i.selectionStart=i.selectionEnd=b.length;$('ac').hidden=true;i.focus()}
let theme=localStorage.getItem('agentloom_theme')||'auto';
function applyTheme(){document.documentElement.dataset.theme=theme==='auto'?'':theme;$('th').textContent={auto:'主题: 自动',light:'主题: 浅色',dark:'主题: 深色'}[theme]}

function boot(){
 $('authf').onsubmit=e=>{e.preventDefault();try{if(window.Notification&&Notification.permission==='default')Notification.requestPermission()}catch(x){}login($('tok').value.trim())};
 $('out').onclick=logout;$('new').onclick=home;$('menu').onclick=()=>$('app').classList.toggle('open');
 $('comp').onsubmit=e=>{e.preventDefault();send()};
 $('in').onkeydown=e=>{const ac=$('ac');if(!ac.hidden){const bs=[...ac.children];if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();acI=(acI+(e.key==='ArrowDown'?1:-1)+bs.length)%bs.length;acUpdate();return}if(e.key==='Enter'||e.key==='Tab'){e.preventDefault();acPick(bs[acI].dataset.a);return}if(e.key==='Escape'){ac.hidden=true;return}}
  if(e.key==='Escape'&&!$('stop').hidden){e.preventDefault();interrupt();return}
  if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send()}};
 $('in').oninput=e=>{e.target.style.height='auto';e.target.style.height=Math.min(e.target.scrollHeight,240)+'px';acI=0;acUpdate()};
 $('in').onpaste=e=>{const fs=[...((e.clipboardData&&e.clipboardData.files)||[])];if(fs.length){e.preventDefault();addFiles(fs)}};
 $('tgt').onchange=()=>{if(cur)localStorage.setItem('agentloom_tgt_'+cur,$('tgt').value);else localStorage.setItem('agentloom_tgt',$('tgt').value);renderCfgSum()};
 $('stop').onclick=()=>interrupt();$('att').onclick=()=>{$('file').dataset.thread='';$('file').click()};
 $('file').onchange=e=>{const fs=[...e.target.files];const toThread=!!e.target.dataset.thread;e.target.value='';if(fs.length)addFiles(fs,toThread)};
 let dragN=0;const main=$('main');
 main.addEventListener('dragenter',e=>{if([...(e.dataTransfer.types||[])].includes('Files')){dragN++;$('drop').hidden=false}});
 main.addEventListener('dragleave',()=>{if(--dragN<=0){dragN=0;$('drop').hidden=true}});
 main.addEventListener('dragover',e=>{if([...(e.dataTransfer.types||[])].includes('Files'))e.preventDefault()});
 main.addEventListener('drop',e=>{dragN=0;$('drop').hidden=true;if(e.dataTransfer.files&&e.dataTransfer.files.length){e.preventDefault();addFiles([...e.dataTransfer.files])}});
 document.addEventListener('toggle',e=>{const d=e.target;if(d&&d.dataset&&d.dataset.k){d.open?openTools.add(d.dataset.k):openTools.delete(d.dataset.k)}},true);
 document.addEventListener('click',e=>{const x=s=>e.target.closest(s);let el;
  if(el=x('[data-rs]'))restart(el.dataset.rs);
  else if(el=x('[data-stop]'))interrupt(el.dataset.stop);
  else if(el=x('[data-a]'))acPick(el.dataset.a);
  else if(el=x('[data-opentk]'))$('tk').click();
  else if(el=x('[data-rv]'))jfetch('/api/tokens/'+encodeURIComponent(el.dataset.rv),{method:'DELETE'}).then(r=>{toast(r.ok?'已吊销凭证':'吊销失败');loadTk()});
  else if(el=x('[data-cp]'))copyText(el.dataset.cp==='t'?issued.token:el.dataset.cp==='m'?JSON.stringify(issued.mcp_config,null,2):issued.worker_command);
  else if(el=x('[data-pv]'))preview(el.dataset.pv);
  else if(el=x('[data-f]'))dl(el.dataset.f,el.dataset.fn);
  else if(el=x('[data-rmf]')){if(confirm('删除这个文件？'))jfetch('/api/artifacts/'+encodeURIComponent(el.dataset.rmf),{method:'DELETE'}).then(r=>{toast(r.ok?'已删除':'删除失败');loadFiles()})}
  else if(el=x('[data-rmatt]')){atts=atts.filter(a=>a.key!==el.dataset.rmatt);renderAtts()}
  else if(el=x('[data-steps]')){const i=el.dataset.steps,s=el.closest('.b').querySelector('.steps');if(s){s.hidden=!s.hidden;s.hidden?exp.delete('s'+i):exp.add('s'+i);el.textContent=el.textContent.replace(/^(查看过程|收起过程)/,s.hidden?'查看过程':'收起过程')}}
  else if(el=x('[data-goto]')){[$('srd'),$('fild')].forEach(d=>d.open&&d.close());select(el.dataset.goto)}
  else if(el=x('[data-reset]')){const n=el.dataset.reset;if(confirm(`清空 @${n} 在这个对话里的上下文，下一条消息开启新会话？`))jfetch(`/api/threads/${encodeURIComponent(cur)}/reset_session`,{method:'POST',headers:jh,body:JSON.stringify({agent:n})}).then(r=>toast(r.ok?'已开启新会话':'操作失败：'+errOf(r)))}
  else if(el=x('[data-me]')){const m=memCache.find(y=>y.id===el.dataset.me);if(m){editingMem=m.id;$('mscope').value=m.scope;$('mtitle').value=m.title;$('mcontent').value=m.content;$('madd').textContent='保存修改';$('medit').textContent='正在编辑：'+m.title;$('mcontent').focus()}}
  else if(el=x('[data-md]')){if(confirm('删除这条记忆？'))jfetch('/api/memories/'+encodeURIComponent(el.dataset.md),{method:'DELETE'}).then(()=>loadMems())}
  else if(el=x('[data-d]')){el.disabled=true;jfetch(`/api/approvals/${encodeURIComponent(el.dataset.id)}/decide`,{method:'POST',headers:jh,body:JSON.stringify({decision:el.dataset.d})}).then(r=>{if(!r.ok){toast('审批失败：'+errOf(r));el.disabled=false}else{const a=apprs.find(y=>y.id===el.dataset.id);if(a)Object.assign(a,r.data.approval);renderDec();scheduleLive();renderRail()}})}
  else if(el=x('.ti'))select(el.dataset.t);
  else if(el=x('.chip[data-n]')){if(e.shiftKey||!cur)mention(el.dataset.n);else{$('tgt').value=el.dataset.n;$('tgt').onchange()}}
  else if(el=x('.chip[data-q]')){$('in').value=el.dataset.q;$('in').focus()}
  else if(el=x('.node'))mention(el.dataset.n);
  else if(el=x('.cp')){const r=el.closest('.row'),m=r&&msgs[+r.dataset.i];if(m)copyText(m.content||'')}});
 $('ren').onclick=rename;$('cls').onclick=toggleClosed;$('del').onclick=delThread;
 $('setb').onclick=openSettings;$('setb2').onclick=openSettings;$('setsave').onclick=saveSettings;$('setx').onclick=()=>$('setd').close();
 $('filb').onclick=()=>{$('fild').showModal();loadFiles()};$('filx').onclick=()=>$('fild').close();$('filq').oninput=loadFiles;$('filup').onclick=()=>{$('file').dataset.thread='1';$('file').click()};
 $('pvx').onclick=()=>{$('pvd').close();$('pv').innerHTML=''};$('pvdl').onclick=()=>pvArt&&dl(pvArt.id,pvArt.filename);
 $('mem').onclick=()=>{$('memd').showModal();loadMems()};$('memx').onclick=()=>$('memd').close();$('madd').onclick=saveMem;let mqT=null;$('mq').oninput=()=>{clearTimeout(mqT);mqT=setTimeout(loadMems,250)};
 $('srch').onclick=()=>{$('srd').showModal();$('srq').focus()};$('srx').onclick=()=>$('srd').close();$('srq').oninput=()=>{clearTimeout(srT);srT=setTimeout(runSearch,300)};
 $('tk').onclick=()=>{$('iss').innerHTML='';$('tkd').showModal();loadTk()};$('tkx').onclick=()=>$('tkd').close();$('mk').onclick=mkTk;
 document.querySelectorAll('dialog').forEach(d=>d.addEventListener('click',e=>{if(e.target===d)d.close()}));
 $('th').onclick=()=>{theme={auto:'light',light:'dark',dark:'auto'}[theme];localStorage.setItem('agentloom_theme',theme);applyTheme()};
 $('who').onclick=()=>{$('nm').value=me;$('nmd').showModal();$('nm').select()};
 const saveNm=()=>{const v=$('nm').value.trim();if(v){me=v.slice(0,24);localStorage.setItem('agentloom_sender',me);renderRail()}$('nmd').close()};
 $('nms').onclick=saveNm;$('nmx').onclick=()=>$('nmd').close();$('nm').onkeydown=e=>{if(e.key==='Enter')saveNm()};
 $('ts').oninput=renderRail;
 $('jump').onclick=()=>{$('feed').scrollTop=$('feed').scrollHeight;$('jump').hidden=true};
 $('feed').onscroll=()=>{const f=$('feed');if(f.scrollHeight-f.scrollTop-f.clientHeight<60)$('jump').hidden=true;if(f.scrollTop<80)loadOlder()};
 document.addEventListener('keydown',e=>{if(document.querySelector('dialog[open]'))return;
  if((e.metaKey||e.ctrlKey)&&e.shiftKey&&(e.key==='F'||e.key==='f')){e.preventDefault();$('srch').click()}
  else if((e.metaKey||e.ctrlKey)&&e.key==='k'){e.preventDefault();$('app').classList.add('open');$('ts').focus()}
  else if(e.key==='/'&&!/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)){e.preventDefault();$('in').focus()}});
 setInterval(renderRail,60000);
 applyTheme();if(token)login(token);else $('auth').hidden=false}
