// Normal packaged launch: no extension-development/test flags that alter startup.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { once } = require('node:events');
const { _electron } = require('../vscode/node_modules/playwright-core');

test('normal startup shows Home and minimal controls retain their native window actions', { timeout: 90000 }, async t => {
	const project = path.resolve(__dirname, '..');
	const profile = path.join(project, '.build', `window-controls-profile-${Date.now()}`);
	await fs.mkdir(path.join(profile, 'User'), { recursive: true });
	await fs.writeFile(path.join(profile, 'User/settings.json'), JSON.stringify({ 'regalia.dashboardUrl': 'http://127.0.0.1:9' }));
	const env = { ...process.env };
	env.REGALIA_INSTANCE_DIR = path.join(profile, 'instances');
	delete env.ELECTRON_RUN_AS_NODE; delete env.VSCODE_DEV;
	const application = await _electron.launch({ executablePath: path.join(project, 'VSCode-win32-x64/Regalia Code.exe'),
		env, cwd: project, args: [`--user-data-dir=${profile}`, `--extensions-dir=${path.join(profile, 'extensions')}`,
			'--disable-workspace-trust', '--skip-welcome', '--skip-release-notes', '--disable-updates', '--disable-telemetry'] });
	const child = application.process();
	let logs = '';
	child.stdout?.on('data', chunk => { logs += chunk; });
	child.stderr?.on('data', chunk => { logs += chunk; });
	const exited = once(child, 'exit');
	t.after(async () => {
		await fs.writeFile(path.join(project, '.build/window-controls-ui.log'), logs);
		try { await application.close(); } catch { /* Closing the test window disconnects the test driver. */ }
		if (child.exitCode === null) { child.kill(); }
	});
	const page = await application.firstWindow();
	page.on('console', message => { logs += '\n[renderer] ' + message.type() + ': ' + message.text(); });
	page.on('pageerror', error => { logs += '\n[renderer error] ' + error.stack; });
	page.on('requestfailed', request => { logs += '\n[request failed] ' + request.url() + ': ' + request.failure()?.errorText; });
	await page.waitForURL(url => url.toString().includes('workbench.html'));
	page.setDefaultTimeout(20000);
	await page.getByRole('tab', { name: /Regalia Home/ }).waitFor();
	let homeFrame;
	for (let i = 0; i < 150 && !homeFrame; i++) {
		for (const frame of page.frames()) {
			if (await frame.locator('#recent .empty, #recent .project-row').count()) { homeFrame = frame; break; }
		}
		if (!homeFrame) { await new Promise(resolve => setTimeout(resolve, 100)); }
	}
	if (!homeFrame) {
		await page.screenshot({ path: path.join(project, '.build/window-controls-home.png') });
		const contents = await application.evaluate(({ webContents }) => webContents.getAllWebContents().map(contents => ({ url: contents.getURL(), type: contents.getType() })));
		const frames = [];
		for (const frame of page.frames()) { frames.push({ url: frame.url(), text: (await frame.locator('body').innerText().catch(() => '')).slice(0, 700) }); }
		await fs.writeFile(path.join(project, '.build/window-controls-home-debug.json'), JSON.stringify({ contents, frames }, null, 2));
	}
	assert.ok(homeFrame, 'Home renders its content and receives its offline project state');
	await homeFrame.getByRole('heading', { name: 'Pick up where you left off.' }).waitFor();
	const controls = page.locator('.part.titlebar .window-controls-container > button.window-icon');
	assert.equal(await controls.count(), 3, 'Three custom buttons replace native controls');
	const masks = await controls.evaluateAll(buttons => buttons.map(button => getComputedStyle(button, '::before').maskImage));
	assert.ok(masks.every(mask => mask.includes('data:image/svg+xml')), 'Every control uses a minimal SVG glyph');
	await page.screenshot({ path: path.join(project, '.build/window-controls-home.png') });
	const maximized = () => page.locator('.monaco-workbench.maximized').count();
	const waitMaximized = value => page.waitForFunction(expected => document.querySelector('.monaco-workbench').classList.contains('maximized') === expected, value, { polling: 100 });
	if (await maximized()) { await page.getByRole('button', { name: 'Restore', exact: true }).click(); await waitMaximized(false); }
	await page.getByRole('button', { name: 'Maximize', exact: true }).click(); await waitMaximized(true);
	await page.getByRole('button', { name: 'Restore', exact: true }).click(); await waitMaximized(false);
	const nativeWindow = await application.browserWindow(page);
	await page.getByRole('button', { name: 'Minimize', exact: true }).click();
	for (let i = 0; i < 50 && !await nativeWindow.evaluate(window => window.isMinimized()); i++) { await new Promise(resolve => setTimeout(resolve, 100)); }
	assert.equal(await nativeWindow.evaluate(window => window.isMinimized()), true);
	await nativeWindow.evaluate(window => window.restore());
	const closing = page.locator('.part.titlebar .window-close').click().catch(error => { if (!page.isClosed()) { throw error; } });
	await exited;
	await closing;
	await fs.writeFile(path.join(project, '.build/window-controls-results.json'), JSON.stringify({ passed: true,
		checks: ['normal Home startup', 'three labeled SVG controls', 'maximize', 'restore', 'minimize', 'close'] }, null, 2));
});
