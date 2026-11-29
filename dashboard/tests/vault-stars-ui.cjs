// Run with node --test tests/vault-stars-ui.cjs (requires the editor checkout's Playwright and Edge).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const readline = require('node:readline');
const { chromium } = require('../../projects/regalia-code/vscode/node_modules/playwright-core');

test('vault stars persist, jump into unloaded folders, stay live, and fit both themes', { timeout: 90000 }, async t => {
	const scratch = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-stars-ui-'));
	const root = path.join(scratch, 'vault');
	await fs.mkdir(path.join(root, 'projects/parser/src'), { recursive: true });
	await fs.mkdir(path.join(root, 'research'), { recursive: true });
	await fs.writeFile(path.join(root, 'Home.md'), '# Home\n[[projects/parser/README]]\n');
	await fs.writeFile(path.join(root, 'projects/parser/README.md'), '# Parser\n');
	const serverCode = String.raw`
import os, sys
from pathlib import Path
os.environ['REGALIA_UPDATE_CHECK'] = '0'
scratch = Path(sys.argv[1])
os.environ['REGALIA_VAULT'] = str(scratch / 'vault')
os.environ['REGALIA_INSTANCE_DIR'] = str(scratch / 'instances')
import paths
paths.data_dir = lambda: scratch / 'state'
paths.data_dir().mkdir()
import app, config
config.update({'onboarded': True, 'landing_enabled': False,
               'personalization': {'show_jobs': False, 'show_news': False}})
from werkzeug.serving import make_server
server = make_server('127.0.0.1', 0, app.app, threaded=True)
print('http://127.0.0.1:' + str(server.server_port), flush=True)
server.serve_forever()
`;
	const python = process.platform === 'win32' ? 'py' : 'python3';
	const server = spawn(python, [...(python === 'py' ? ['-3'] : []), '-u', '-c', serverCode, scratch],
		{ cwd: path.resolve(__dirname, '..'), stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
	let errors = '';
	server.stderr.on('data', chunk => { errors += chunk; });
	const exited = once(server, 'exit');
	let browser;
	t.after(async () => {
		await browser?.close();
		server.kill(); await exited;
		const target = path.resolve(scratch), temporary = path.resolve(os.tmpdir()) + path.sep;
		assert.ok(target.startsWith(temporary) && path.basename(target).startsWith('regalia-stars-ui-'));
		await fs.rm(target, { recursive: true, force: true });
	});
	const lines = readline.createInterface({ input: server.stdout });
	const url = await Promise.race([once(lines, 'line').then(([line]) => line), exited.then(() => { throw new Error(errors); })]);
	browser = await chromium.launch({ channel: 'msedge', headless: true });
	const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
	// The map check does not need the first-run model/voice warm-up sequence.
	await page.addInitScript(() => sessionStorage.setItem('regalia-booted', '1'));
	page.setDefaultTimeout(12000);
	const pageErrors = [], counts = {};
	page.on('pageerror', error => pageErrors.push(error.message));
	page.on('request', request => {
		const pathname = new URL(request.url()).pathname;
		counts[pathname] = (counts[pathname] || 0) + 1;
	});
	await page.route('**/*', route => {
		if (!route.request().url().startsWith(url)) { return route.abort(); }
		return route.continue();
	});
	await page.goto(url);
	await page.locator('.nav[data-view="browse"]').click();
	await page.getByRole('button', { name: 'Expand projects', exact: true }).click();
	await page.getByRole('button', { name: 'Expand parser', exact: true }).click();
	await page.locator('#vault-tree [data-star-path="projects/parser/src"]').click();
	await page.getByTitle('Jump to projects/parser/src', { exact: true }).waitFor();
	await page.reload();
	await page.locator('.nav[data-view="browse"]').click();
	await page.getByTitle('Jump to projects/parser/src', { exact: true }).click();
	await page.locator('.vault-tree-row.selected .vault-tree-label').filter({ hasText: 'src' }).waitFor();
	assert.equal(await page.locator('#vault-inspector .vi-title').textContent(), 'src');
	const output = path.resolve(__dirname, '../../output/vault-stars-qa');
	await fs.mkdir(output, { recursive: true });
	await page.evaluate(() => { document.documentElement.dataset.motion = 'full'; });
	await page.screenshot({ path: path.join(output, 'dark-wide.png'), fullPage: true });
	await page.evaluate(() => { window.__applyAppearance({ theme: 'light', accent: '' }); document.documentElement.dataset.motion = 'reduced'; });
	await page.screenshot({ path: path.join(output, 'light-wide.png'), fullPage: true });
	await page.locator('#vault-inspector [data-star-path="projects/parser/src"]').click();
	await page.waitForFunction(() => !document.querySelector('#vault-starred .vault-starred-open'));
	await page.locator('#vault-tree [data-star-path="projects/parser"]').click();
	await page.getByTitle('Jump to projects/parser', { exact: true }).waitFor();
	await page.setViewportSize({ width: 390, height: 844 });
	const shortcut = await page.locator('.vault-toolbar').getByRole('button', { name: 'Starred', exact: true }).boundingBox();
	assert.ok(shortcut.x >= 0 && shortcut.x + shortcut.width <= 390, 'The Starred toolbar action fits without horizontal panning');
	await page.locator('.vault-toolbar').getByRole('button', { name: 'Starred', exact: true }).click();
	await page.waitForTimeout(300);
	const drawer = await page.locator('.vault-tree-panel').boundingBox();
	assert.ok(drawer.x >= 0 && drawer.x + drawer.width <= 390, 'The full Starred drawer fits the narrow viewport');
	const star = await page.locator('#vault-starred .vault-star-btn').boundingBox();
	assert.ok(star.x + star.width <= 390, 'The unstar action remains reachable');
	await page.screenshot({ path: path.join(output, 'light-narrow.png'), fullPage: true });
	assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'Narrow layout has no document overflow');
	await page.setViewportSize({ width: 1440, height: 1000 });
	await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
	await page.waitForTimeout(600);
	for (const key of Object.keys(counts)) { counts[key] = 0; }
	await page.waitForTimeout(13000);
	assert.ok(counts['/api/vault-revision'] > 0, 'Existing fingerprint poll is active');
	assert.deepEqual(['/api/tasks', '/api/vault-map/slice', '/api/vault-stars'].map(key => counts[key] || 0), [0, 0, 0], 'A quiet vault causes no data refetches');
	await fs.rename(path.join(root, 'projects/parser'), path.join(root, 'projects/renamed-parser'));
	await page.getByTitle('projects/parser is unavailable', { exact: true }).waitFor();
	await page.locator('#vault-starred [data-star-path="projects/parser"]').click();
	await page.waitForFunction(() => !document.querySelector('#vault-starred .vault-starred-open'));
	assert.deepEqual(pageErrors, []);
});
