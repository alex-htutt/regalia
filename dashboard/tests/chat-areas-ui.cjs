// node --test tests/chat-areas-ui.cjs (editor checkout's Playwright and Edge).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const readline = require('node:readline');
const { chromium } = require('../../projects/regalia-code/vscode/node_modules/playwright-core');

test('folder chats persist, move between areas, and show live edits on collapsed map branches', { timeout: 90000 }, async t => {
  const scratch = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-chat-areas-'));
  const root = path.join(scratch, 'vault');
  await fs.mkdir(path.join(root, 'projects/parser/src'), { recursive: true });
  await fs.mkdir(path.join(root, 'research'), { recursive: true });
  await fs.mkdir(path.join(root, 'empty'), { recursive: true });
  await fs.writeFile(path.join(root, 'Home.md'), '# Home\n');
  await fs.writeFile(path.join(root, 'research/notes.md'), '# Notes\n');
  const serverCode = String.raw`
import os, sys, threading
from pathlib import Path
os.environ['REGALIA_UPDATE_CHECK'] = '0'
scratch = Path(sys.argv[1])
os.environ['REGALIA_VAULT'] = str(scratch / 'vault')
os.environ['REGALIA_INSTANCE_DIR'] = str(scratch / 'instances')
import paths
paths.data_dir = lambda: scratch / 'state'
paths.data_dir().mkdir()
import app, config
config.update({'onboarded': True, 'landing_enabled': False, 'default_tier': 'fast',
               'personalization': {'show_jobs': False, 'show_news': False}})
release = threading.Event()
def fake_turn(messages, tier, system=None, model=None, attachments=None, edit_mode=False, emit=None, **kwargs):
    if emit:
        emit({'type': 'tool', 'tool': 'write_note', 'input': {'path': 'research/notes.md'}})
    release.wait(35)
    (scratch / 'vault/research/notes.md').write_text('# Updated notes\n', encoding='utf-8')
    if emit:
        emit({'type': 'tool_result', 'tool': 'write_note', 'ok': True, 'output': 'Saved'})
    return {'reply': 'Notes updated.', 'model': 'fixture-model'}
app._run_chat_turn = fake_turn
app.app.add_url_rule('/__finish', 'test_finish', lambda: (release.set() or {'ok': True}), methods=['POST'])
from werkzeug.serving import make_server
server = make_server('127.0.0.1', 0, app.app, threaded=True)
print('http://127.0.0.1:' + str(server.server_port), flush=True)
server.serve_forever()
`;
  const server = spawn(process.platform === 'win32' ? 'py' : 'python3',
    [...(process.platform === 'win32' ? ['-3'] : []), '-u', '-c', serverCode, scratch],
    { cwd: path.resolve(__dirname, '..'), stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
  let errors = '', browser;
  server.stderr.on('data', chunk => { errors += chunk; });
  const exited = once(server, 'exit');
  t.after(async () => {
    await browser?.close(); server.kill(); await exited;
    const target = path.resolve(scratch), temporary = path.resolve(os.tmpdir()) + path.sep;
    assert.ok(target.startsWith(temporary) && path.basename(target).startsWith('regalia-chat-areas-'));
    await fs.rm(target, { recursive: true, force: true });
  });
  const lines = readline.createInterface({ input: server.stdout });
  const url = await Promise.race([once(lines, 'line').then(([line]) => line), exited.then(() => { throw new Error(errors); })]);
  browser = await chromium.launch({ channel: 'msedge', headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  page.setDefaultTimeout(12000);
  await page.addInitScript(() => sessionStorage.setItem('regalia-booted', '1'));
  const pageErrors = [], counts = {};
  page.on('pageerror', error => pageErrors.push(error.message));
  page.on('request', request => { const name = new URL(request.url()).pathname; counts[name] = (counts[name] || 0) + 1; });
  await page.route('**/*', route => {
    const address = route.request().url();
    if (!address.startsWith(url)) return route.abort();
    const name = new URL(address).pathname;
    if (name === '/api/router/status') return route.fulfill({ json: { fast: { available: true, model: 'fixture-model' } } });
    if (name === '/api/agent/models') return route.fulfill({ json: { tiers: { fast: { available: true, models: ['fixture-model'] } } } });
    if (name === '/api/ollama/models') return route.fulfill({ json: { models: ['fixture-model'], default: 'fixture-model' } });
    return route.continue();
  });
  await page.goto(url);
  await page.locator('.nav[data-view="browse"]').click();
  await page.getByRole('button', { name: 'Expand projects', exact: true }).click();
  await page.getByRole('button', { name: 'Expand parser', exact: true }).click();
  await page.locator('.vault-tree-label').filter({ hasText: /^DIRparser$/ }).click();
  await page.locator('#vault-inspector').getByRole('button', { name: 'New chat here', exact: true }).click();
  await page.waitForFunction(() => chatConvo()?.loaded && chatConvo().area === 'projects/parser');
  const cid = await page.evaluate(() => activeChat);
  assert.equal(await page.locator('#chat-area').count(), 0, 'Assignment uses the map instead of a dropdown');
  assert.equal(await page.locator('#chat-area-open').textContent(), 'projects / parser ↗');
  assert.equal(await page.locator('.chat-area-group').getAttribute('data-area'), 'projects/parser');
  await page.locator('#chat-text').fill('Update my parser notes');
  await page.locator('#chat-send').click();
  await page.waitForFunction(() => chatConvo()?.stream?.events.some(event => event.type === 'tool'));
  await page.locator('.nav[data-view="browse"]').click();
  await page.getByRole('button', { name: 'Collapse projects', exact: true }).click();
  const expanded = await page.evaluate(() => [...vaultGraph.expanded].sort());
  await page.waitForFunction(() => document.querySelectorAll('.vault-tree-row.agent-editing').length >= 2);
  assert.deepEqual(await page.evaluate(() => [...vaultGraph.expanded].sort()), expanded, 'Activity preserves collapsed branches');
  const research = page.locator('.vault-tree-row').filter({ has: page.locator('.vault-tree-label', { hasText: 'research' }) });
  await research.locator('.vault-tree-agent').first().click();
  await page.locator('#vault-inspector .vi-run').filter({ hasText: 'research/notes.md' }).waitFor();
  assert.equal(await page.locator('#vault-inspector .vi-title').textContent(), 'research');
  const output = path.resolve(__dirname, '../../output/chat-areas-qa'); await fs.mkdir(output, { recursive: true });
  await page.screenshot({ path: path.join(output, 'dark-map.png'), fullPage: true });
  await page.evaluate(() => { window.__applyAppearance({ theme: 'light', accent: '' }); document.documentElement.dataset.motion = 'reduced'; });
  await page.screenshot({ path: path.join(output, 'light-map.png'), fullPage: true });
  await page.locator('#vault-inspector .vi-run').click();
  await page.waitForFunction(id => activeChat === id, cid);
  assert.equal(await page.evaluate(() => chatConvo().area), 'projects/parser', 'Cross-folder edits do not move the chat');
  // A reply still belongs to its original conversation when another one is open.
  await page.locator('.chat-side .chat-new').click();
  await page.waitForFunction(id => activeChat !== id && chatConvo()?.loaded, cid);
  const second = await page.evaluate(() => activeChat);
  await page.request.post(url + '/__finish');
  await page.waitForFunction(id => chats[id].msgs.some(message => message.content === 'Notes updated.'), cid);
  assert.equal(await page.evaluate(() => activeChat), second);
  assert.equal(await page.locator('#chat-log').getByText('Notes updated.', { exact: true }).count(), 0);
  await page.evaluate(id => switchChat(id), cid);
  await page.locator('#chat-log').getByText('Notes updated.', { exact: true }).waitFor();
  await page.getByRole('button', { name: 'Choose area', exact: true }).click();
  await page.locator('#vault-area-pick').waitFor();
  assert.ok(await page.locator('#vault-area-pick-use').isDisabled());
  await page.locator('.vault-tree-label').filter({ hasText: /^DIRresearch$/ }).click();
  assert.equal((await (await page.request.get(url + '/api/chats/' + cid)).json()).area, 'projects/parser', 'Selection is a preview until applied');
  await page.locator('#vault-area-pick-cancel').click();
  assert.equal(await page.evaluate(() => chatConvo().area), 'projects/parser', 'Cancel preserves the assignment');
  await page.getByRole('button', { name: 'Choose area', exact: true }).click();
  await page.locator('#vault-graph .vault-node[data-kind="folder"]').filter({ hasText: /research/ }).click();
  await page.screenshot({ path: path.join(output, 'light-area-picker.png'), fullPage: true });
  await page.evaluate(() => window.__applyAppearance({ theme: 'dark', accent: '' }));
  await page.screenshot({ path: path.join(output, 'dark-area-picker.png'), fullPage: true });
  await page.evaluate(() => window.__applyAppearance({ theme: 'light', accent: '' }));
  await page.locator('#vault-area-pick-use').click();
  await page.waitForFunction(() => chatConvo().area === 'research' && !chatConvo().movingArea);
  await page.getByRole('button', { name: 'Choose area', exact: true }).click();
  await page.locator('#vault-area-pick-general').click();
  await page.waitForFunction(() => chatConvo()?.area === '' && !chatConvo().movingArea);
  assert.ok(await page.locator('#chat-area-general').isVisible());
  await page.getByRole('button', { name: 'Choose area', exact: true }).click();
  await page.locator('#vault-search').fill('src');
  await page.locator('.vault-tree-label').filter({ hasText: /^DIRsrc$/ }).click();
  await page.waitForFunction(() => vaultAreaPicker?.path === 'projects/parser/src');
  await page.keyboard.press('Escape');
  assert.equal(await page.evaluate(() => chatConvo().area), '', 'Escape cancels nested-folder selection');
  await page.getByRole('button', { name: 'Choose area', exact: true }).click();
  await page.locator('#vault-graph .vault-node[data-kind="folder"]').filter({ hasText: /research/ }).click();
  await page.locator('#vault-area-pick-use').click();
  await page.waitForFunction(() => chatConvo()?.area === 'research' && !chatConvo().movingArea);
  await page.screenshot({ path: path.join(output, 'light-chat.png'), fullPage: true });
  await page.evaluate(() => window.__applyAppearance({ theme: 'dark', accent: '' }));
  await page.screenshot({ path: path.join(output, 'dark-chat.png'), fullPage: true });
  await page.reload(); await page.locator('.nav[data-view="chat"]').click();
  await page.waitForFunction(id => chats[id]?.loaded && chats[id].area === 'research', cid);
  assert.equal(await page.locator('#chat-area-open').textContent(), 'research ↗');
  await page.locator('#chat-area-open').click();
  await page.locator('#vault-inspector .vi-chat').filter({ hasText: 'Update my parser notes' }).waitFor();
  await page.waitForFunction(() => !document.querySelector('.vault-tree-row.agent-active'));
  await page.locator('#vault-inspector .vi-chat').filter({ hasText: 'Update my parser notes' }).click();
  await page.evaluate(() => { window.__applyAppearance({ theme: 'light', accent: '' }); document.documentElement.dataset.motion = 'reduced'; });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: path.join(output, 'light-narrow.png'), fullPage: true });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'Narrow chat has no page overflow');
  await page.getByRole('button', { name: 'Choose area', exact: true }).click();
  await page.screenshot({ path: path.join(output, 'light-area-picker-narrow.png'), fullPage: true });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'Narrow map picker has no page overflow');
  await page.locator('#vault-area-pick-cancel').click();
  const polls = counts['/api/vault-activity'] || 0;
  await page.waitForTimeout(1800);
  assert.equal(counts['/api/vault-activity'] || 0, polls, 'Activity polling stops outside Browse');
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.locator('.nav[data-view="browse"]').click();
  await page.locator('.vault-tree-label').filter({ hasText: /^DIRempty$/ }).click();
  await page.locator('#vault-inspector').getByRole('button', { name: 'View conversations', exact: true }).click();
  await page.getByText('Start a new chat in this area.', { exact: true }).waitFor();
  assert.equal(await page.evaluate(() => activeChat), null, 'An empty area never displays an unrelated conversation');
  await page.locator('.chat-side .chat-new').click();
  await page.waitForFunction(() => chatConvo()?.loaded && chatConvo().area === 'empty');
  // The same folder menu works in the graph and the map sidebar, with the
  // selected area carried through the existing reusable-agent editor.
  await page.locator('.nav[data-view="browse"]').click();
  await page.locator('.vault-tree-label').filter({ hasText: /^DIRresearch$/ }).click({ button: 'right' });
  await page.getByRole('menuitem', { name: 'Create agent here', exact: true }).click();
  assert.equal(await page.locator('#custom-scope').inputValue(), 'research');
  await page.locator('#custom-name').fill('Research area agent');
  await page.locator('#custom-instructions').fill('Read the notes in this area and summarize findings.');
  await page.getByRole('button', { name: 'Save agent', exact: true }).click();
  await page.locator('#custom-agent-list h4').filter({ hasText: 'Research area agent' }).waitFor();
  const agents = await (await page.request.get(url + '/api/agent-definitions')).json();
  assert.equal(agents.agents.find(agent => agent.name === 'Research area agent').scope, 'research');
  await page.locator('.nav[data-view="browse"]').click();
  if (await page.locator('#vault-inspector .vi-close').isVisible()) await page.locator('#vault-inspector .vi-close').click();
  await page.locator('#vault-graph .vault-node[data-kind="folder"]').filter({ hasText: /projects/ }).click({ button: 'right' });
  await page.getByRole('menuitem', { name: 'Create agent here', exact: true }).click();
  assert.equal(await page.locator('#custom-scope').inputValue(), 'projects');
  await page.locator('#custom-name').fill('Projects area agent');
  await page.locator('#custom-instructions').fill('Review the projects in this area.');
  await page.screenshot({ path: path.join(output, 'area-agent-editor.png'), fullPage: true });
  await page.getByRole('button', { name: 'Save agent', exact: true }).click();
  await page.locator('#custom-agent-list h4').filter({ hasText: 'Projects area agent' }).waitFor();
  await page.locator('.nav[data-view="browse"]').click();
  await page.locator('#vault-search').fill('src');
  await page.locator('.vault-tree-label').filter({ hasText: /^DIRsrc$/ }).click({ button: 'right' });
  await page.getByRole('menuitem', { name: 'Create agent here', exact: true }).click();
  assert.equal(await page.locator('#custom-scope').inputValue(), 'projects/parser/src', 'Nested map folders retain their full scope');
  await page.getByRole('button', { name: 'Close', exact: true }).click();
  assert.deepEqual(pageErrors, []);
});
