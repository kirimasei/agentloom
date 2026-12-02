import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const htmlPath = path.resolve(__dirname, '../src/agentloom/hub/static/index.html');
const html = fs.readFileSync(htmlPath, 'utf-8');

const match = html.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(match, 'Expected <script> block in index.html');
const scriptCode = match[1];

// Stub minimal browser globals so functions can be evaluated cleanly in Node
const sandbox = {
  console,
  Math,
  Date,
  JSON,
  Array,
  Object,
  String,
  Number,
  RegExp,
  Map,
  Set,
  Promise,
  localStorage: {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
  },
  document: {
    documentElement: { dataset: {} },
    addEventListener: () => {},
    getElementById: () => ({ addEventListener: () => {}, style: {}, classList: { add: () => {}, remove: () => {}, toggle: () => false }, dataset: {} }),
    querySelectorAll: () => [],
    createElement: () => ({ style: {}, classList: { add: () => {}, remove: () => {} }, setAttribute: () => {} }),
  },
  window: {},
  navigator: {},
  location: { protocol: 'http:', host: '127.0.0.1:3000' },
  performance: { now: () => 0 },
  setTimeout,
  clearTimeout,
  setInterval: () => 0,
  clearInterval: () => {},
};

vm.createContext(sandbox);
vm.runInContext(scriptCode, sandbox);

// 1. Verify XSS escaping in Markdown renderer
const xssOut = sandbox.formatContent('<img src=x onerror="alert(1)"> **ok**');
assert.ok(!xssOut.includes('<img'), 'HTML tags must be escaped');
assert.ok(xssOut.includes('&lt;img'), 'Escaped tag should remain visible as text');
assert.ok(xssOut.includes('<strong>ok</strong>'), 'Markdown bold should render');

// 2. Verify code-block isolation and email skipping for @mentions
const mdOut = sandbox.formatContent(
  'Contact dev@example.com or run `npm i @types/node`\n```bash\n@ignored-node\n```\nPing @worker-a'
);
assert.ok(!mdOut.includes('>@types/node</span>'), 'Inline code @types must not turn into mention');
assert.ok(!mdOut.includes('">@ignored-node</span>'), 'Fenced code @mention must not turn into mention');
assert.ok(!mdOut.includes('">@example</span>'), 'Email domain must not turn into mention');
assert.ok(mdOut.includes('>@worker-a</span>'), 'Real @mention should be highlighted');
assert.equal((mdOut.match(/class="mention"/g) || []).length, 1, 'Only @worker-a should have mention class');

// 3. Verify dynamic node profile reads meta safely and rejects invalid CSS colors
vm.runInContext(`
  agents = {
    'custom-vps': {
      online: true,
      meta: { region: 'Tokyo · Linode', color: '#38bdf8', backend: 'cli:claude' },
    },
    'bad-color-node': {
      online: true,
      meta: { color: 'red;position:fixed' },
    },
  };
`, sandbox);
const prof = sandbox.prof('custom-vps');
assert.equal(prof.c, '#38bdf8');
assert.equal(prof.region, 'Tokyo · Linode');

const badProf = sandbox.prof('bad-color-node');
assert.match(badProf.c, /^(#[0-9a-f]{6}|hsl\()/i, 'Invalid hex color must fall back to safe palette');
assert.ok(!badProf.c.includes('position:fixed'), 'Malicious CSS injection must be rejected');

// 4. Verify server-parsed mentionsOf filtering, artifact bar, and approval card XSS escaping
assert.deepEqual(
  Array.from(vm.runInContext("mentionsOf({ mentions: ['custom-vps', 'ghost-node'], content: '@bad-color-node' })", sandbox)),
  ['custom-vps'],
  'mentionsOf should prefer server mentions filtered by known agents'
);
assert.deepEqual(
  Array.from(vm.runInContext("mentionsOf({ content: 'ping @bad-color-node and @unknown' })", sandbox)),
  ['bad-color-node'],
  'mentionsOf should fall back to content parsing filtered by known agents'
);

assert.equal(vm.runInContext('fmt(2048)', sandbox), '2.0 KB', 'Size formatting should work');

// 4. Approval cards: escaping + decision buttons depend on the principal's ACL
vm.runInContext("princ = { can_control: true, allowed_agents: ['*'] }", sandbox);
const toolApr = {
  id: 'apr_1', action: 'tool:Bash', requester: 'node-1', target_agent: 'node-1', status: 'pending',
  summary: 'Bash', payload: { kind: 'tool', tool_name: 'Bash', input: { command: 'echo <img src=x onerror=alert(1)>' },
  options: ['allow_once', 'allow_always', 'deny'], reason: '<b>why</b>' },
};
const aprHtml = sandbox.aprCard(toolApr, true);
assert.ok(!aprHtml.includes('<img'), 'Tool input must be escaped');
assert.ok(!aprHtml.includes('<b>why'), 'Policy reason must be escaped');
assert.ok(aprHtml.includes('data-d="allow_once"') && aprHtml.includes('总是允许') && aprHtml.includes('拒绝'), 'All options rendered');

vm.runInContext("princ = { can_control: false, allowed_agents: ['other-node'] }", sandbox);
const aprOpHtml = sandbox.aprCard({ ...toolApr, payload: { ...toolApr.payload } }, true);
assert.ok(!aprOpHtml.includes('data-d='), 'Operator outside the node ACL must not see decision buttons');
vm.runInContext("princ = { can_control: false, allowed_agents: ['node-1'] }", sandbox);
assert.ok(sandbox.aprCard(toolApr, true).includes('data-d="deny"'), 'Operator with node access can decide');

// 5. Tool cards escape inputs/outputs and summarise common tools
const card = sandbox.toolCard({ id: 't1', name: 'Edit', status: 'done',
  input: { file_path: '/tmp/<x>.py', old_string: '<script>a</script>', new_string: 'b' }, output: '<iframe>' });
assert.ok(!card.includes('<script>a') && !card.includes('<iframe>') && !card.includes('<x>'), 'Tool card must escape');
assert.ok(card.includes('<div class="d">') && card.includes('<div class="a">') && card.includes('+1') && card.includes('−1'), 'Edit renders a line diff with counts');
assert.equal(sandbox.toolSummary('Bash', { command: 'ls -la' }), 'ls -la');
assert.equal(sandbox.toolSummary('Read', { file_path: '/etc/hosts' }), '/etc/hosts');
// Codex file changes arrive as unified diffs
const patch = { file_path: 'src/a.py', changes: [
  { path: 'src/a.py', kind: 'update', diff: '--- a/src/a.py\n+++ b/src/a.py\n@@ -1,2 +1,2 @@\n keep\n-old <b>\n+new\n' },
  { path: 'src/new.py', kind: 'add', diff: 'print(1)\n' },
] };
const pd = sandbox.editDiff('ApplyPatch', patch);
assert.equal(pd.a, 2, 'ApplyPatch counts added lines (update + new file)');
assert.equal(pd.d, 1, 'ApplyPatch counts removed lines');
const pHtml = sandbox.toolDetail('ApplyPatch', patch);
assert.ok(pHtml.includes('class="diff"') && pHtml.includes('src/new.py') && pHtml.includes('old &lt;b&gt;'), 'ApplyPatch renders an escaped diff');
assert.ok(!pHtml.includes('+++ b/'), 'diff file headers are dropped');
assert.equal(vm.runInContext("toolLabel('mcp__agentloom__memory_save')", sandbox), 'memory_save · agentloom');
const truncated = sandbox.parseInput({ _truncated: '{"a":1' });
assert.equal(truncated._raw, '{"a":1', 'Truncated tool input falls back to raw text');

// 6. Live run event folding
vm.runInContext("cur = 'th1'; agents = { cc: { online: true, meta: {} } }; requestAnimationFrame = () => 0;", sandbox);
for (const ev of [
  { kind: 'text', delta: 'Hel' }, { kind: 'text', delta: 'lo' },
  { kind: 'tool_pending', id: 'x1', name: 'Bash' },
  { kind: 'tool_start', id: 'x1', name: 'Bash', input: { command: 'ls' } },
  { kind: 'tool_end', id: 'x1', is_error: false, output: 'a.txt' },
  { kind: 'text', delta: 'done' },
]) sandbox.applyEvent('cc', 'th1', 'run_1', ev);
const run = vm.runInContext('runs.cc', sandbox);
assert.equal(run.items.length, 3, 'text / tool / text');
assert.equal(run.items[0].v, 'Hello');
assert.equal(run.items[1].status, 'done');
assert.equal(run.items[1].output, 'a.txt');

// 5. Ensure no private host/node strings remain hardcoded in index.html
assert.ok(!html.includes('us-hermes'), 'index.html should not hardcode us-hermes');
assert.ok(!html.includes('sg-hermes'), 'index.html should not hardcode sg-hermes');
assert.ok(!html.includes('/root/.secrets'), 'index.html should not hardcode /root/.secrets');

assert.equal(typeof sandbox.head, 'function', 'head() must be defined');
assert.equal(typeof sandbox.render, 'function', 'render() must be defined');

console.log('ALL UI SCRIPT CHECKS PASSED');
