const { test } = require('node:test');
const assert = require('node:assert/strict');
const { mkdirSync, mkdtempSync, readFileSync, rmSync } = require('node:fs');
const { dirname, join, resolve } = require('node:path');
const { createRequire } = require('node:module');
const { execFileSync } = require('node:child_process');
const { runInNewContext } = require('node:vm');
const { renderToStaticMarkup } = require('react-dom/server');
const root = resolve(__dirname, '../..'), temp = join(root, '.tmp');
mkdirSync(temp, { recursive: true });
const output = mkdtempSync(join(temp, 'account-usage-control-'));
process.on('exit', () => { assert.equal(dirname(output), temp); rmSync(output, { recursive: true, force: true }); });
const pkg = require.resolve('typescript/package.json', { paths: [root] });
execFileSync(process.execPath, [resolve(dirname(pkg), require(pkg).bin.tsc), '--ignoreConfig', '--strict', '--target', 'ES2022',
  '--module', 'Node16', '--types', 'node', '--jsx', 'react-jsx', '--skipLibCheck', '--rootDir', 'desktop', '--outDir', output,
  'desktop/renderer/src/AccountUsageControl.tsx', 'desktop/main/claudeLogin.ts', 'desktop/renderer/src/global.d.ts'], { cwd: root, stdio: 'inherit' });

test('account limits load on entering the page and show independent remaining quotas and reset times', async () => {
  const path = join(output, 'renderer/src/AccountUsageControl.js');
  const localRequire = createRequire(path);
  const slots = [], effects = [], calls = [], responses = {};
  let cursor = 0;
  const hooks = {
    useId() { return 'account-usage-heading'; },
    useEffect(callback, deps) {
      const index = cursor++;
      const previous = slots[index];
      if (previous && deps.every((value, position) => value === previous.deps[position])) return;
      effects.push(() => {
        previous?.cleanup?.();
        slots[index] = { deps, cleanup: callback() };
      });
    },
    useState(initial) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = initial;
      return [slots[index], (next) => { slots[index] = typeof next === 'function' ? next(slots[index]) : next; }];
    },
  };
  const exports = {};
  runInNewContext(readFileSync(path, 'utf8'), { exports, window: { orchestrator: {
    request(method, { provider }) {
      calls.push([method, provider]);
      return new Promise((resolve, reject) => { responses[provider] = { resolve, reject }; });
    },
  } }, require: (name) => name === 'react' ? hooks : localRequire(name) });
  const render = (active = true) => {
    cursor = 0;
    const tree = exports.AccountUsageControl({ active });
    for (const effect of effects.splice(0)) effect();
    return tree;
  };
  const refreshButton = () => render().props.children[0].props.children[1];

  render(false);
  assert.deepEqual(calls, []);
  render();
  assert.equal(refreshButton().props.disabled, true);
  assert.deepEqual(calls, [['providers.accountUsage', 'codex'], ['providers.accountUsage', 'claude']]);
  responses.claude.resolve({ status: 'available',
    five_hour: { used_percent: 42, resets_at: null, reset_label: 'Dec 3, 1:50pm (Asia/Seoul)' }, weekly: null });
  await new Promise((done) => setImmediate(done));
  const partial = renderToStaticMarkup(render());
  assert.match(partial, /Claude.*5시간.*58% 남음.*주간.*미제공/);
  assert.match(partial, /<meter aria-label="Claude 5시간 한도 잔여량" min="0" max="100" value="58"/);
  assert.match(partial, /<details.*리셋 시간.*12월 3일 오후 1시 50분 \(한국 시간\)/);
  assert.equal(refreshButton().props.disabled, true);
  responses.codex.reject(Error('Codex connection failed'));
  await new Promise((done) => setImmediate(done));
  assert.match(renderToStaticMarkup(render()), /Codex.*사용량을 확인하지 못했습니다/);
  assert.equal(refreshButton().props.disabled, false);
  refreshButton().props.onClick();
  render();
  assert.equal(calls.length, 4);
  responses.codex.resolve({ status: 'api_key', five_hour: null, weekly: null });
  responses.claude.resolve({ status: 'available', five_hour: null,
    weekly: { used_percent: 55, resets_at: null, reset_label: 'Dec 6, 12pm (Asia/Seoul)' } });
  await new Promise((done) => setImmediate(done));
  assert.match(renderToStaticMarkup(render()), /<details.*리셋 시간.*12월 6일 오후 12시 \(한국 시간\)/);

  refreshButton().props.onClick();
  render();
  const oldResponses = { ...responses };
  render(false);
  render();
  assert.equal(calls.length, 8);
  responses.codex.resolve({ status: 'api_key', five_hour: null, weekly: null });
  responses.claude.resolve({ status: 'signed_out', five_hour: null, weekly: null });
  oldResponses.codex.resolve({ status: 'available',
    five_hour: { used_percent: 100, resets_at: null, reset_label: '' }, weekly: null });
  oldResponses.claude.reject(Error('old connection failed'));
  await new Promise((done) => setImmediate(done));
  const refreshed = renderToStaticMarkup(render());
  assert.match(refreshed, /API 키로 연결됨.*구독 계정으로 로그인/);
  assert.doesNotMatch(refreshed, /<meter|<details|0% 남음|role="dialog"/);
});

test('Windows Claude login opens an interactive console and reports launcher failures', async () => {
  const modulePath = join(output, 'main/claudeLogin.js'), local = createRequire(modulePath), exports = {};
  const calls = [];
  runInNewContext(readFileSync(modulePath, 'utf8'), { exports, process: { platform: 'win32' },
    require: name => name === 'node:child_process' ? { execFile(executable, args, options, complete) {
      calls.push({ executable, args, options, complete });
    } } : local(name) });
  function loginScript(index) {
    const launcher = Buffer.from(calls[index].args.at(-1), 'base64').toString('utf16le');
    assert.match(launcher, /\$ErrorActionPreference = 'Stop'/);
    assert.match(launcher, /Start-Process .* -WindowStyle Normal /);
    const login = launcher.match(/-ArgumentList '-NoLogo -NoProfile -NoExit -EncodedCommand ([A-Za-z0-9+/=]+)'/);
    assert.ok(login);
    return Buffer.from(login[1], 'base64').toString('utf16le');
  }
  const pending = exports.openClaudeLogin('isolated-temp');
  assert.equal(calls[0].executable, 'powershell.exe');
  assert.equal(loginScript(0), 'claude auth login');
  assert.equal(calls[0].options.shell, false);
  assert.equal(calls[0].options.windowsHide, true);
  assert.equal(calls[0].options.cwd, 'isolated-temp');
  let resolved = false;
  void pending.then(() => { resolved = true; });
  await Promise.resolve();
  assert.equal(resolved, false);
  calls[0].complete(null);
  assert.equal(await pending, true);

  const selected = String.raw`C:\Program Files\O'Neil\claude.cmd`;
  const selectedLogin = exports.openClaudeLogin('isolated-temp', selected);
  assert.equal(loginScript(1), String.raw`& 'C:\Program Files\O''Neil\claude.cmd' auth login`);
  calls[1].complete(null);
  assert.equal(await selectedLogin, true);

  const failure = exports.openClaudeLogin('isolated-temp');
  calls[2].complete(new Error('private detail'));
  await assert.rejects(failure, error => /Claude 로그인 터미널/.test(error.message) && !error.message.includes('private detail'));
});

test('macOS Claude login passes a selected executable as an AppleScript argument', () => {
  const modulePath = join(output, 'main/claudeLogin.js'), local = createRequire(modulePath), exports = {};
  runInNewContext(readFileSync(modulePath, 'utf8'), { exports, process: { platform: 'darwin' }, require: local });
  const selected = "/Users/example/Claude's Tools/claude";
  const command = exports.claudeLoginCommand('darwin', selected);
  assert.equal(command.executable, 'osascript');
  assert.equal(command.args.at(-1), selected);
  assert.match(command.args.join(' '), /quoted form of item 1 of argv/);
  assert.equal(command.args.filter(value => value.includes(selected)).length, 1);
  assert.deepEqual(Array.from(exports.claudeLoginCommand('linux', selected).args), ['-e', selected, 'auth', 'login']);
});
