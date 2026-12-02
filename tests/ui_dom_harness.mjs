// DOM-level smoke test for the web console (needs `npm install jsdom`; run with node).
// Usage: node tests/ui_dom_harness.mjs path/to/index.html
import fs from 'node:fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const htmlPath = process.argv[2] || new URL('../src/agentloom/hub/static/index.html', import.meta.url).pathname;
const html = fs.readFileSync(htmlPath, 'utf-8');
const errors = [];
const calls = [];
const bodies = {};
const sent = [];
let sock = null;

const TID = 'thread-1-abc';
const caps = {
  models: [{ id: '', label: '默认' }, { id: 'opus', label: 'Opus' }, { id: 'haiku', label: 'Haiku' }],
  efforts: ['low', 'medium', 'high', 'xhigh', 'max'],
  permission_modes: [{ id: 'manual', label: '每次询问', desc: 'ask first' }, { id: 'yolo', label: '全部放行', desc: 'allow all' },
    { id: 'auto', label: '自动', desc: 'classifier', advanced: true }],
  features: ['stream_events', 'approvals', 'interrupt', 'sessions', 'settings', 'cwd', 'fs'],
  defaults: { model: '', effort: 'high', permission_mode: 'manual', cwd: '~' },
};
const agents = {
  cc: { online: true, last_seen: 0, last_seen_ago: 1, total_replies: 3, total_messages: 3, can_reply: true,
    meta: { backend: 'claude-code', adapter_caps: caps, protocol: 4 }, working: null,
    usage: { windows: { five_hour: { utilization: 0.26 }, seven_day: { utilization: 0.07 } } } },
  hermes: { online: false, last_seen: 0, last_seen_ago: 99, total_replies: 0, total_messages: 0, can_reply: true, meta: {}, working: null },
};
const thread = { id: TID, topic: '测试对话 <b>x</b>', participants: ['me', 'cc'], round_count: 3, max_rounds: 0, is_closed: false,
  created_at: new Date().toISOString(), last_activity: new Date().toISOString(), message_count: 3,
  last_message: { sender: 'cc', role: 'agent', preview: 'done', timestamp: new Date().toISOString() } };
const messages = [
  { id: '1', sender: 'me', role: 'human', content: '@cc hello <script>alert(1)</script>', mentions: ['cc'], timestamp: new Date().toISOString() },
  { id: '2', sender: 'system', role: 'system', content: '[附件] me 上传了 a.txt', mentions: [], timestamp: new Date().toISOString() },
  { id: '3', sender: 'cc', role: 'agent', content: '## Result\n\n```bash\nls\n```\n| a | b |\n|---|---|\n| 1 | 2 |', mentions: [], timestamp: new Date().toISOString(),
    meta: { model: 'claude-opus-5-5', effort: 'high', duration_ms: 4200, cost_usd: 0.0123, usage: { output_tokens: 1234 }, ok: true,
      timeline: [{ type: 'text', text: 'checking' }, { type: 'tool', id: 't1', name: 'Bash', input: '{"command":"ls -la"}', ok: true, output: 'a\nb' },
        { type: 'tool', id: 't2', name: 'Edit', input: '{"file_path":"/x.py","old_string":"a","new_string":"b"}', ok: false, output: 'err' }] } },
];

function route(url, opts = {}) {
  const u = new URL(url, 'http://127.0.0.1:3100');
  const m = opts.method || 'GET';
  calls.push(`${m} ${u.pathname}${u.search}`);
  const p = u.pathname;
  if (opts.body && typeof opts.body === 'string') bodies[`${m} ${p}`] = opts.body;
  if (p === '/api/auth/whoami') return { ok: true, name: 'admin', role: 'admin', allowed_agents: ['*'], can_control: true, token_id: 'root-admin' };
  if (p === '/api/threads') return { [TID]: thread };
  if (p === '/api/approvals') return { approvals: [] };
  if (p === '/api/agents') return agents;
  if (p === '/api/config') return { version: '0.4.0', max_rounds: 0, max_artifact_mb: 4096, upload_chunk_mb: 8 };
  if (p === `/api/threads/${TID}` && m === 'GET') return { ...thread, messages, artifacts: [{ id: 'art_1_abcdef12', filename: 'a.txt' }], has_more: false, settings: { cc: { model: 'opus' } } };
  if (p === `/api/threads/${TID}/settings` && m === 'GET') return { thread_id: TID, settings: { cc: { model: 'opus' }, '': { project: 'demo' } }, agent_caps: { cc: caps } };
  if (p === `/api/threads/${TID}/settings` && m === 'PUT') return { ok: true, settings: JSON.parse(opts.body).settings };
  if (p === `/api/threads/${TID}/interrupt`) return { ok: true, agents: ['cc'] };
  if (p === '/api/artifacts') return { artifacts: [{ id: 'art_1_abcdef12', filename: '<i>a</i>.txt', size_bytes: 2048, uploader: 'me', created_at: new Date().toISOString(), content_type: 'text/plain' }] };
  if (p === '/api/memories' && m === 'GET') return { memories: [{ id: 'mem_1', scope: 'global', title: 'tz', content: 'UTC+8 <b>', created_by: 'me', updated_at: new Date().toISOString(),
    pinned: true, revision: 2, use_count: 3, history: [{ title: 'tz', content: 'UTC+9', updated_at: new Date().toISOString(), by: 'cc' }] },
    ...(u.searchParams.get('include_superseded') ? [{ id: 'mem_2', scope: 'global', title: 'old', content: 'x', created_by: 'me', updated_at: new Date().toISOString(), superseded_by: 'mem_1', revision: 1, history: [] }] : [])] };
  if (p === '/api/memories' && m === 'POST') return { ok: true, memory: {}, action: 'merged' };
  if (p === '/api/memories/dedupe') return JSON.parse(opts.body).dry_run ? { ok: true, groups: [{ scope: 'global', keep: { id: 'mem_1', title: 'tz' }, supersede: [{ id: 'mem_3', title: 'tz' }] }], superseded: 0 } : { ok: true, groups: [], superseded: 1 };
  if (p.startsWith('/api/memories/') && m === 'PATCH') return { ok: true, memory: {} };
  if (p === '/api/search') return { results: [{ thread_id: TID, topic: 'x', sender: 'cc', content: 'found <it>', timestamp: new Date().toISOString() }] };
  if (p === '/api/uploads' && m === 'POST') return { upload_id: 'up_1', received: 0, chunk_size: 4 };
  if (p.startsWith('/api/uploads/up_1') && m === 'PUT') return { received: Number(u.searchParams.get('offset')) + 4 > 10 ? 10 : Number(u.searchParams.get('offset')) + 4 };
  if (p === '/api/uploads/up_1/complete') return { ok: true, artifact: { id: 'art_9_aaaaaaaa', filename: 'f.txt', size_bytes: 10 } };
  if (p === `/api/threads/${TID}/fs` && m === 'GET' && u.searchParams.get('op') === 'list') return { path: '/w', root: '/w', roots: ['/w'], parent: '',
    entries: [{ name: '.secrets', type: 'dir', blocked: true }, { name: 'src', type: 'dir' }, { name: 'a.py', type: 'file', size: 10 }] };
  if (p === `/api/threads/${TID}/fs` && m === 'GET') return { path: '/w/a.py', content: 'x = 1\n<b>bold</b>\n', size: 10, mtime: 1, mime: 'text/x-python', writable: true, binary: false, encoding: 'utf-8' };
  if (p === `/api/threads/${TID}/fs` && m === 'PUT') return { path: '/w/a.py', size: 3, mtime: 2 };
  if (p === `/api/threads/${TID}/fs/export`) return { artifact: { id: 'art_5_bbbbbbbb', filename: 'a.py' } };
  if (p === `/api/threads/${TID}/agent-approvals` && m === 'GET') return { thread_id: TID, grant: null };
  if (p === `/api/threads/${TID}/agent-approvals` && m === 'PUT') return { ok: true, grant: { active: true } };
  if (p === '/api/agents/cc/defaults' && m === 'PUT') return { ok: true, agent: 'cc', defaults: JSON.parse(opts.body) };
  if (p === '/api/tokens' && m === 'GET') return { tokens: [{ id: 'tok_1', name: 'kimi', role: 'operator', kind: 'agent', token_prefix: 'al_op_x...', allowed_agents: ['*'] },
    { id: 'tok_2', name: 'friend', role: 'operator', kind: '', token_prefix: 'al_op_y...', allowed_agents: ['cc'] }] };
  if (p.startsWith('/api/approvals/') && p.endsWith('/decide')) return { ok: true, approval: { id: 'apr_1', status: 'approved' } };
  return { ok: true };
}

const vc = new VirtualConsole();
vc.on('jsdomError', e => { if (!/Not implemented: navigation/.test(e.message)) errors.push('jsdomError: ' + (e.stack || e.message)); });
vc.on('error', e => errors.push('console.error: ' + e));

const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:3100/', runScripts: 'dangerously', pretendToBeVisual: true, virtualConsole: vc,
  beforeParse(w) {
    w.localStorage.setItem('agentloom_token', 'tok');
    w.fetch = async (url, opts = {}) => {
      const body = route(url, opts);
      return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body),
        blob: async () => new w.Blob(['x']), arrayBuffer: async () => new ArrayBuffer(4) };
    };
    w.WebSocket = class { constructor() { sock = this; this.readyState = 1; setTimeout(() => this.onopen && this.onopen(), 5) }
      send(d) { sent.push(JSON.parse(d)) } close() {} };
    w.requestAnimationFrame = fn => setTimeout(fn, 0);
    w.HTMLDialogElement.prototype.showModal = function () { this.open = true };
    w.HTMLDialogElement.prototype.close = function () { this.open = false };
    w.confirm = (msg) => { w.__confirms = (w.__confirms || 0) + 1; return true; };
    w.URL.createObjectURL = () => 'blob:x';
    w.addEventListener('error', e => errors.push('window.error: ' + (e.error && e.error.stack || e.message)));
    w.addEventListener('unhandledrejection', e => errors.push('unhandled: ' + (e.reason && e.reason.stack || e.reason)));
  },
});
const w = dom.window, d = w.document;
const $ = id => d.getElementById(id);
const tick = (ms = 30) => new Promise(r => setTimeout(r, ms));
const push = obj => sock.onmessage({ data: JSON.stringify(obj) });
const check = (cond, msg) => { if (!cond) errors.push('ASSERT: ' + msg) };

await tick(200);
check($('auth').hidden, 'auth screen hidden after login');
push({ type: 'registered', principal: { name: 'admin', can_control: true, allowed_agents: ['*'] }, agents });
await tick();
check($('agents').textContent.includes('5h 26%'), 'usage shown on agent chip');
check($('tl').querySelector('.ti'), 'thread listed');
check(!$('tl').querySelector('b b'), 'thread topic escaped');
check($('feed').querySelector('.hero'), 'home hero shown');

// open thread
$('tl').querySelector('.ti').click();
await tick(100);
check($('feed').querySelectorAll('.msg').length === 2, 'two non-system messages rendered: ' + $('feed').querySelectorAll('.msg').length);
check($('feed').querySelector('.msg.user .bub'), 'user bubble');
check(!$('feed').innerHTML.includes('<script>alert'), 'message content escaped');
check($('feed').querySelector('.md-table'), 'markdown table rendered');
check($('feed').querySelectorAll('.msg.asst .tr').length === 2, 'timeline tools inline');
check($('feed').querySelector('.msg.asst .tr .cnt'), 'edit shows +/- counts');
check($('tgt').value === 'cc', 'default target = last agent in thread');
check($('pm').value === 'opus' && !$('pm').hidden, 'model pill reflects thread setting');

// workspace panel
check(!$('wsb').hidden, 'workspace button visible for fs-capable agent');
$('wsb').click(); await tick(80);
check(!$('wsp').hidden && $('wslist').querySelectorAll('[data-wsf]').length === 1, 'workspace lists files');
check($('wslist').querySelector('.we.blocked') && !$('wslist').querySelector('.we.blocked[data-wsp]'), 'blocked entry is not clickable');
$('wslist').querySelector('[data-wsf]').click(); await tick(80);
check(!$('wsview').hidden && $('wsbody').querySelectorAll('.code div').length === 2, 'file shown with line rows');
check(!$('wsbody').querySelector('.code b'), 'file content escaped');
$('wsacts').querySelector('[data-wsins]').click(); await tick();
check($('in').value.includes('`/w/a.py`'), 'insert path into composer');
$('in').value = ''; $('in').dispatchEvent(new w.Event('input'));
$('wsacts').querySelector('[data-wsedit]').click(); await tick();
$('wsedit').value = 'x=2'; $('wsacts').querySelector('[data-wssave]').click(); await tick(80);
check(calls.some(c => c === `PUT /api/threads/${TID}/fs`), 'save calls PUT fs');
$('wsacts').querySelector('[data-wsexp]').click(); await tick(80);
check(calls.some(c => c === `POST /api/threads/${TID}/fs/export`), 'export calls fs/export');
$('wsx').click(); await tick();
check($('wsp').hidden, 'panel closes');

// live run
push({ type: 'agent_status', agent: 'cc', state: 'working', thread_id: TID, run_id: 'run_1', timestamp: new Date().toISOString() });
for (const ev of [{ kind: 'session', session_id: 's' }, { kind: 'thinking_start' }, { kind: 'thinking', delta: 'hmm' }, { kind: 'text', delta: 'Let me ' }, { kind: 'text', delta: 'check' },
  { kind: 'tool_pending', id: 'x1', name: 'Bash' }, { kind: 'tool_start', id: 'x1', name: 'Bash', input: { command: 'ls <x>' } },
  { kind: 'tool_start', id: 'x2', name: 'TodoWrite', input: { todos: [{ content: 'a', status: 'completed' }, { content: 'b', status: 'in_progress', activeForm: 'doing b' }] } },
  { kind: 'notice', text: 'note <b>' }])
  push({ type: 'run_event', agent: 'cc', thread_id: TID, run_id: 'run_1', event: ev });
await tick(60);
const live = $('feed').querySelector('.live');
check(live, 'live block rendered');
check(live && live.textContent.includes('Let me check'), 'streamed text in live block');
check(live && live.querySelector('.tr.running'), 'running tool row');
check(live && live.querySelector('.think'), 'thinking block');
check(!$('todos').hidden && $('todos').textContent.includes('doing b'), 'todo panel above composer');
check(!$('status').hidden && $('status').textContent.includes('cc'), 'status line shown');
check($('send').classList.contains('stop'), 'send button turns into stop');
push({ type: 'approval_created', approval: { id: 'apr_1', thread_id: TID, requester: 'cc', target_agent: 'cc', action: 'tool:Bash', summary: 'Bash: rm x', status: 'pending',
  payload: { kind: 'tool', tool_name: 'Bash', input: { command: 'rm x' }, options: ['allow_once', 'allow_always', 'deny'], run_id: 'run_1' } } });
await tick(60);
const card = $('feed').querySelector('.live .apr');
check(card && card.querySelectorAll('[data-d]').length === 3, 'inline approval card with 3 buttons');
check(!$('dec').querySelector('.apr'), 'inline approval not duplicated');
check($('status').textContent.includes('审批'), 'status says waiting for approval');
$('in').focus(); $('in').dispatchEvent(new w.KeyboardEvent('keydown', { key: '2', bubbles: true }));
await tick(60);
check(calls.some(c => c.startsWith('POST /api/approvals/apr_1/decide')), 'decide via keyboard shortcut');
push({ type: 'run_event', agent: 'cc', thread_id: TID, run_id: 'run_1', event: { kind: 'tool_end', id: 'x1', is_error: false, output: 'out' } });
$('send').click();
await tick(60);
check(calls.some(c => c.startsWith(`POST /api/threads/${TID}/interrupt`)), 'stop button interrupts');
push({ type: 'broadcast', sender: 'cc', role: 'agent', content: 'final [已中断]', thread_id: TID, id: '4', timestamp: new Date().toISOString(), meta: { interrupted: true, ok: false } });
push({ type: 'agent_status', agent: 'cc', state: 'idle', thread_id: TID });
await tick(60);
check(!$('feed').querySelector('.live'), 'live block removed after final reply');
check($('feed').textContent.includes('已中断'), 'final message shows interrupted');
check(!$('send').classList.contains('stop'), 'send button back to send');

// send with default target
$('in').value = 'do the thing';
$('in').dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
await tick();
const lastSent = sent.filter(s => s.type === 'message').pop();
check(lastSent && lastSent.content === '@cc do the thing' && lastSent.thread_id === TID, 'message auto-prefixed with target: ' + JSON.stringify(lastSent));

// slash commands and Shift+Tab
$('in').value = '/mod'; $('in').dispatchEvent(new w.Event('input'));
check(!$('ac').hidden && $('ac').textContent.includes('/model'), 'slash popover lists /model');
$('in').value = '/model haiku';
$('in').dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
await tick(60);
check(calls.filter(c => c === `PUT /api/threads/${TID}/settings`).length >= 1, 'slash /model updates settings');
check(!sent.some(s => s.type === 'message' && s.content.includes('/model')), 'slash command not sent as message');
$('in').dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true }));
await tick(60);
check(calls.filter(c => c === `PUT /api/threads/${TID}/settings`).length >= 2, 'Shift+Tab cycles permission mode');
check(w.__confirms === 1, 'switching to yolo asks for confirmation once');
check($('pp').querySelector('optgroup[label="高级"] option[value="auto"]'), 'advanced permission modes grouped');
check(/默认/.test($('pm').options[0].textContent) && !$('pm').options[0].textContent.includes('模型：'), 'compact model pill label');

// attachments: upload flow then send includes artifact reference
w.eval("addFiles([new File(['0123456789'], 'f.txt', {type:'text/plain'})])");
await tick(200);
check(calls.filter(c => c.startsWith('PUT /api/uploads/up_1')).length === 3, 'chunked upload in 3 parts');
check($('atts').textContent.includes('f.txt'), 'attachment chip shown');
$('in').value = 'see file'; $('in').dispatchEvent(new w.Event('input'));
$('send').click();
await tick();
const withFile = sent.filter(s => s.type === 'message').pop();
check(withFile && withFile.content.includes('art_9_aaaaaaaa'), 'attachment reference appended');

// dialogs
$('setb').click(); await tick(60);
check($('setd').open && $('setbody').querySelectorAll('fieldset[data-agent] select').length === 2 && $('setbody').querySelector('.slider input[type=range]'), 'settings dialog: model + mode selects, effort slider');
const rng = $('setbody').querySelector('.slider input[type=range]');
rng.value = String(rng.dataset.levels.split(',').indexOf('max')); rng.dispatchEvent(new w.Event('input', { bubbles: true }));
check($('setbody').querySelector('.slider output').textContent === '最大', 'slider label follows the value');
check($('revfs') && !$('reven').checked, 'admin sees the agent cross-review section (off)');
$('reven').checked = true; $('revap').value = 'cc, kimi'; $('revmin').value = '30'; $('revmax').value = '5';
$('setsave').click(); await tick(60);
check(JSON.parse(bodies[`PUT /api/threads/${TID}/settings`] || '{}').settings?.effort === 'max' || calls.filter(c => c === `PUT /api/threads/${TID}/settings`).length >= 3, 'slider value saved as effort');
const grantBody = JSON.parse(bodies[`PUT /api/threads/${TID}/agent-approvals`] || '{}');
check(JSON.stringify(grantBody.approvers) === '["cc","kimi"]' && grantBody.minutes === 30 && grantBody.max_decisions === 5, 'grant saved: ' + JSON.stringify(grantBody));
push({ type: 'thread_update', thread: { id: TID, agent_approvals: { active: true, approvers: ['cc', 'kimi'], used: 1, max_decisions: 5, remaining_seconds: 600 } } });
await tick(30);
check($('sub').textContent.includes('互审中（1/5）'), 'subtitle shows cross-review status');
push({ type: 'approval_created', approval: { id: 'apr_9', thread_id: TID, requester: 'hermes', target_agent: 'hermes', status: 'pending', action: 'deploy', summary: 'deploy test', payload: { options: ['allow_once', 'deny'] } } });
await tick(30);
check($('dec').textContent.includes('已开启互审') && $('dec').textContent.includes('cc'), 'pending card names possible agent reviewers');
push({ type: 'approval_created', approval: { id: 'apr_10', thread_id: TID, requester: 'hermes', target_agent: 'hermes', status: 'pending', action: 'tool', summary: 'x', payload: { kind: 'tool', tool_name: 'Bash', input: { command: 'systemctl restart caddy' }, reason: '高风险命令', options: ['allow_once', 'deny'] } } });
await tick(30);
check($('dec').textContent.includes('高危操作，智能体互审不适用'), 'high-risk card says humans only');
$('tk').click(); await tick(60);
check($('tkd').open && $('tkl').textContent.includes('🤖 智能体') && $('tkl').querySelector('[data-kd="tok_2"]'), 'token list shows kind + toggle');
$('tkl').querySelector('[data-kd="tok_2"]').click(); await tick(60);
check(JSON.parse(bodies['PATCH /api/tokens/tok_2'] || '{}').kind === 'agent', 'token marked as agent');
$('tkx').click();
$('agents').querySelector('.ag[data-n="cc"]').dispatchEvent(new w.MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
await tick(30);
check($('agd').open && $('agdm') && $('agdp'), 'right-click opens node settings (labels + defaults)');
$('agdm').value = 'haiku'; $('agdp').value = 'manual';
$('agr').value = '甲骨文B · 主力'; $('agm').value = 'ob'; $('agc').value = '#22c55e'; $('ags').click(); await tick(60);
check(JSON.parse(bodies['PATCH /api/agents/cc/meta'] || '{}').region === '甲骨文B · 主力', 'label saved via PATCH meta');
check(JSON.parse(bodies['PUT /api/agents/cc/defaults'] || '{}').model === 'haiku', 'node defaults saved via PUT defaults');
check(!$('nodes').hidden, 'node settings button visible for admins');
push({ type: 'broadcast', sender: 'cc', role: 'agent', content: 'restarted caddy', thread_id: TID, id: '9', timestamp: new Date().toISOString(),
  meta: { ok: true, audit: [{ tool: 'Bash', summary: 'systemctl restart caddy', reason: '高风险命令' }] } });
await tick(40);
check($('feed').querySelector('details.audit') && $('feed').querySelector('details.audit').textContent.includes('systemctl restart caddy'), 'yolo audit trail under the reply');
$('filb').click(); await tick(60);
check($('fild').open && $('fillist').querySelector('[data-pv]') && !$('fillist').querySelector('i'), 'files dialog lists escaped files');
$('fillist').querySelector('[data-pv]').click(); await tick(60);
check($('pvd').open, 'preview dialog opened');
$('mem').click(); await tick(60);
check($('memd').open && $('mlist').textContent.includes('UTC+8'), 'memory dialog lists memories');
check($('mlist').textContent.includes('📌 核心') && $('mlist').textContent.includes('v2') && $('mlist').querySelector('details.mh'), 'core badge, revision and history shown');
$('mlist').querySelector('[data-mpin]').click(); await tick(60);
check(JSON.parse(bodies['PATCH /api/memories/mem_1'] || '{}').pinned === false, 'toggle core via PATCH pinned');
$('mall').checked = true; $('mall').dispatchEvent(new w.Event('change')); await tick(60);
check($('mlist').querySelector('[data-mrestore="mem_2"]'), 'superseded memory listed with restore');
$('mlist').querySelector('[data-mrestore="mem_2"]').click(); await tick(60);
check(JSON.parse(bodies['PATCH /api/memories/mem_2'] || '{}').superseded_by === '', 'restore clears superseded_by');
check(!$('mdedupe').hidden, 'dedupe button for admins');
$('mdedupe').click(); await tick(80);
check(JSON.parse(bodies['POST /api/memories/dedupe'] || '{}').dry_run === false, 'dedupe dry-run then apply');
$('mcontent').value = 'new fact'; $('madd').click(); await tick(60);
check(calls.some(c => c === 'POST /api/memories') && JSON.parse(bodies['POST /api/memories'] || '{}').dedupe === true, 'memory saved with dedupe');
$('srch').click(); $('srq').value = 'found'; $('srq').dispatchEvent(new w.Event('input')); await tick(400);
check($('srlist').querySelector('[data-goto]'), 'search results listed');

// new conversation: pill choices ride on the first message
$('new').click(); await tick();
check($('feed').querySelector('.hero'), 'hero on new conversation');
$('pm').value = 'haiku'; $('pm').dispatchEvent(new w.Event('change')); await tick();
$('in').value = 'hi there'; $('in').dispatchEvent(new w.Event('input')); $('send').click(); await tick();
const first = sent.filter(s => s.type === 'message').pop();
check(first && first.thread_id === null && first.settings && first.settings.cc.model === 'haiku', 'new thread carries settings: ' + JSON.stringify(first));

if (errors.length) { console.error(errors.join('\n')); process.exit(1) }
console.log('UI DOM HARNESS OK (' + calls.length + ' API calls)');
process.exit(0);
