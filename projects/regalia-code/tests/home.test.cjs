const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createRequire } = require('node:module');
const { RecentProjects, normalizeProject, projectKey } = require('../overlay/extensions/regalia/recent-projects');

const folder = name => ({ uri: `file:///projects/${name}`, kind: 'folder', name });
function storage() {
	const values = new Map();
	return { get: (key, fallback) => values.has(key) ? structuredClone(values.get(key)) : fallback,
		update: async (key, value) => { values.set(key, structuredClone(value)); } };
}

test('recent projects retain work order, deduplicate, and persist pins beyond the recent limit', async () => {
	const state = storage();
	const projects = new RecentProjects(state);
	await Promise.all([projects.touch([folder('parser')]), projects.setPinned(folder('parser'), true), projects.touch([folder('robot')])]);
	assert.deepEqual(projects.snapshot([folder('older'), folder('parser')]).recent.map(item => item.name), ['robot', 'parser', 'older']);
	for (let i = 0; i < 25; i++) { await projects.touch([folder(`p${i}`)]); }
	const reopened = new RecentProjects(state);
	assert.equal(reopened.snapshot().recent.length, 20);
	assert.deepEqual(reopened.snapshot().pinned, [folder('parser')]);
	await reopened.setPinned(folder('parser'), false);
	assert.deepEqual(reopened.snapshot().pinned, []);
});

test('removing a recent project suppresses native history without deleting its pin, and reopening restores it', async () => {
	const projects = new RecentProjects(storage());
	await projects.setPinned(folder('parser'), true);
	await projects.remove(folder('parser'));
	assert.equal(projects.snapshot([folder('parser')]).recent.length, 0);
	assert.equal(projects.snapshot().pinned.length, 1);
	await projects.touch([folder('parser')]);
	assert.equal(projects.snapshot().recent.length, 1);
});

test('only local folders and saved workspaces become project targets', () => {
	assert.equal(normalizeProject({ uri: 'file:///projects/parser.code-workspace', kind: 'workspace' }).name, 'parser');
	for (const uri of ['command:evil', 'https://example.test', 'file:///tmp/a?query=x', 'file:///tmp/a#fragment']) {
		assert.equal(normalizeProject({ uri, kind: 'folder' }), undefined);
	}
	assert.equal(normalizeProject({ uri: 'file:///tmp/notes.txt', kind: 'workspace' }), undefined);
	assert.equal(projectKey(normalizeProject(folder('parser/'))), projectKey(folder('parser')));
});

function harness({ online = false, tabs = [], startup = 'none', homeStartup = true } = {}) {
	const messages = [], calls = [];
	const state = storage();
	const disposable = { dispose() {} };
	const event = () => disposable;
	const uri = value => {
		const url = new URL(value);
		return { scheme: url.protocol.slice(0, -1), path: url.pathname, fsPath: decodeURIComponent(url.pathname), toString: () => url.href };
	};
	const panel = { visible: true, webview: { cspSource: 'https://test.webview', asWebviewUri: value => value,
		postMessage: async message => { messages.push(message); }, onDidReceiveMessage: event },
		onDidChangeViewState: event, onDidDispose: event, reveal() {}, dispose() {} };
	const missing = new Set();
	const vscode = {
		ViewColumn: { One: 1 }, ConfigurationTarget: { Global: 1 }, FileType: { Directory: 2, File: 1 },
		Uri: { file: value => uri(`file://${value.replace(/\\/g, '/')}`), parse: uri,
			from: value => value.toString && value.toString() !== '[object Object]' ? value : uri(`file://${value.path}`),
			joinPath: (value, name) => uri(`${value.toString()}/${name}`) },
		workspace: { workspaceFolders: [], onDidChangeWorkspaceFolders: event, onDidSaveTextDocument: event,
			getConfiguration: section => ({ get: key => section === 'workbench' ? startup : homeStartup,
				update: async (key, value) => { homeStartup = value; } }),
			fs: { stat: async value => { if (missing.has(value.toString())) { throw new Error('Missing'); } return { type: value.path.endsWith('.code-workspace') ? 1 : 2 }; } } },
		window: { registerWebviewPanelSerializer: () => disposable, onDidChangeActiveTextEditor: event, onDidChangeWindowState: event,
			tabGroups: { all: [{ tabs }], onDidChangeTabs: event }, createWebviewPanel: () => panel },
		commands: { executeCommand: async (command, ...args) => {
			calls.push([command, ...args]);
			if (command === '_workbench.getRecentlyOpened') { return { workspaces: [
				{ folderUri: uri('file:///projects/parser') },
				{ workspace: { configPath: uri('file:///projects/robot.code-workspace') } },
				{ folderUri: uri('file:///remote/project'), remoteAuthority: 'ssh-remote+other' }
			] }; }
		} }
	};
	const controller = { client: { url: 'http://127.0.0.1:5000' }, identity: { dashboard_id: 'a'.repeat(24) },
		load: async () => { if (!online) { throw new Error('Dashboard offline'); } },
		quests: [{ id: `q_${'a'.repeat(32)}`, title: 'Build a parser', status: 'active', progress: { cleared: 0, stages: 2 }, xp: 5 }],
		arcs: [{ id: `a_${'b'.repeat(32)}`, title: 'Compilers', done: 0, concepts: 2, phase: 'learn' }],
		openQuest: async node => calls.push(['quest', node.questId]),
		openProject: async node => calls.push(['questProject', node.questId]),
		openArc: async node => calls.push(['arc', node.arcId]),
		arcActions: async node => calls.push(['arcActions', node.arcId]) };
	const file = path.resolve(__dirname, '../overlay/extensions/regalia/home.js');
	const nativeRequire = createRequire(file);
	const module = { exports: {} };
	vm.runInNewContext(fs.readFileSync(file, 'utf8'), { module, URL, setTimeout, clearTimeout, require: name => name === 'vscode' ? vscode : nativeRequire(name) }, { filename: file });
	const home = new module.exports.Home({ globalState: state, subscriptions: [], extensionPath: path.dirname(file) }, controller);
	home.panel = panel;
	return { home, messages, calls, controller, vscode, panel, missing, last: () => messages.at(-1) };
}

test('offline Home imports native folders/workspaces, opens them directly, and keeps pins usable', async () => {
	const h = harness();
	await h.home.refresh();
	assert.equal(h.last().connected, false);
	assert.deepEqual(h.last().recent.map(project => project.name), ['parser', 'robot']);
	const project = h.last().recent[1];
	await h.home.handle({ action: 'pin', id: project.id });
	assert.equal(h.last().pinned.length, 1);
	await h.home.handle({ action: 'openProject', id: project.id });
	const opened = h.calls.find(call => call[0] === 'vscode.openFolder');
	assert.equal(opened[1].toString(), project.uri);
	assert.equal(opened[2].forceNewWindow, false);
	await assert.rejects(h.home.handle({ action: 'openProject', id: 'file:///arbitrary/path' }), /list changed/);
	h.missing.add(project.uri);
	await assert.rejects(h.home.handle({ action: 'openProject', id: project.id }), /unavailable/);
});

test('Home quest and arc actions use the listed entity and reject stale dashboard messages', async () => {
	const h = harness({ online: true });
	await h.home.refresh();
	const snapshot = h.last();
	await h.home.handle({ action: 'openQuest', id: snapshot.quests[0].id, connection: snapshot.connection });
	await h.home.handle({ action: 'questProject', id: snapshot.quests[0].id, connection: snapshot.connection });
	await h.home.handle({ action: 'openArc', id: snapshot.arcs[0].id, connection: snapshot.connection });
	assert.ok(h.calls.some(call => call[0] === 'quest'));
	assert.ok(h.calls.some(call => call[0] === 'questProject'));
	assert.ok(h.calls.some(call => call[0] === 'arc'));
	await assert.rejects(h.home.handle({ action: 'openArc', id: 'arbitrary', connection: h.home.connection }), /no longer listed/);
	h.controller.identity.dashboard_id = 'b'.repeat(24);
	await assert.rejects(h.home.handle({ action: 'openQuest', id: snapshot.quests[0].id, connection: snapshot.connection }), /connection changed/);
});

test('startup opens Home only with an empty editor, respecting startup preferences', async () => {
	for (const [options, expected] of [[{}, 1], [{ tabs: [{}] }, 0], [{ startup: 'readme' }, 0], [{ homeStartup: false }, 0]]) {
		const h = harness(options);
		h.home.panel = undefined;
		let shown = 0;
		h.home.show = async () => { shown++; };
		await h.home.startup();
		clearTimeout(h.home.emptyTimer);
		assert.equal(shown, expected);
	}
});

test('Home rechecks late empty workbenches and respects a deliberately closed Home', async () => {
	const h = harness({ tabs: [{}] });
	h.home.panel = undefined;
	let shown = 0;
	h.home.show = async () => { shown++; };
	await h.home.startup();
	assert.equal(shown, 0);
	h.vscode.window.tabGroups.all[0].tabs = [];
	h.home.scheduleEmptyHome();
	await new Promise(resolve => setTimeout(resolve, 160));
	assert.equal(shown, 1);
	h.home.dismissed = true;
	await h.home.showWhenEmpty();
	assert.equal(shown, 1);
});

test('Home HTML restricts script execution and provides labeled keyboard controls', async () => {
	const h = harness();
	await h.home.attach(h.panel);
	assert.match(h.panel.webview.html, /default-src 'none'/);
	assert.match(h.panel.webview.html, /script-src 'nonce-/);
	assert.match(h.panel.webview.html, /aria-labelledby="recent-title"/);
	assert.match(h.panel.webview.html, /<label><input id="startup"/);
});

test('Home browser interactions, themes, narrow layout, and text escaping', {
	skip: process.env.REGALIA_TEST_HOME_UI !== '1' && 'Set REGALIA_TEST_HOME_UI=1 for the headless browser check'
}, async () => {
	const { chromium } = require('../vscode/node_modules/playwright-core');
	const { pathToFileURL } = require('node:url');
	const h = harness({ online: true });
	h.panel.webview.cspSource = 'file:';
	await h.home.projects.setPinned(folder('robot-arm'), true);
	await h.home.projects.touch([folder('parser'), folder('regalia-code'), folder('compiler-lab')]);
	await h.home.attach(h.panel);
	const output = path.resolve(__dirname, '../.build/home-preview.html');
	fs.writeFileSync(output, h.panel.webview.html);
	const browser = await chromium.launch({ channel: 'msedge', headless: true });
	try {
		const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
		const errors = [];
		page.on('pageerror', error => errors.push(error.message));
		await page.exposeFunction('homeDispatch', message => h.home.handle(message));
		await page.addInitScript(() => {
			window.acquireVsCodeApi = () => ({ postMessage: message => window.homeDispatch(message) });
		});
		h.panel.webview.postMessage = message => page.evaluate(value => window.postMessage(value, '*'), message);
		await page.goto(pathToFileURL(output).href);
		await page.getByText('Dashboard connected', { exact: true }).waitFor();
		const theme = async name => {
			const colors = JSON.parse(fs.readFileSync(path.resolve(__dirname, `../overlay/extensions/regalia-theme/themes/${name}.json`), 'utf8')).colors;
			await page.evaluate(colors => {
				for (const [key, value] of Object.entries(colors)) { document.documentElement.style.setProperty(`--vscode-${key.replace(/\./g, '-')}`, value); }
				document.documentElement.style.setProperty('--vscode-font-family', 'Segoe UI, sans-serif');
			}, colors);
		};
		await theme('dark');
		await page.screenshot({ path: path.resolve(__dirname, '../.build/home-dark.png'), fullPage: true });
		await page.getByRole('button', { name: 'Pin parser', exact: true }).click();
		await page.locator('#pinned').getByText('parser', { exact: true }).waitFor();
		assert.equal(h.home.projects.snapshot().pinned.length, 2);
		await page.getByRole('button', { name: 'Unpin parser', exact: true }).click();
		await page.locator('#recent').getByText('parser', { exact: true }).waitFor();
		await page.locator('#recent .project-open').filter({ hasText: 'parser' }).click();
		assert.ok(h.calls.some(call => call[0] === 'vscode.openFolder'));
		await page.getByTitle('Open Build a parser', { exact: true }).click();
		await page.getByTitle('Open Compilers', { exact: true }).click();
		assert.ok(h.calls.some(call => call[0] === 'quest'));
		assert.ok(h.calls.some(call => call[0] === 'arc'));
		await theme('light');
		await page.screenshot({ path: path.resolve(__dirname, '../.build/home-light.png'), fullPage: true });
		await page.setViewportSize({ width: 390, height: 844 });
		await page.screenshot({ path: path.resolve(__dirname, '../.build/home-narrow.png'), fullPage: true });
		assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, 'Narrow layout has no horizontal overflow');
		h.controller.quests[0].title = '<img src=x onerror="window.injected=true">';
		await h.home.refresh();
		await page.getByText(h.controller.quests[0].title, { exact: true }).waitFor();
		assert.equal(await page.locator('#quests img').count(), 0, 'Quest titles are text, not markup');
		assert.deepEqual(errors, []);
	} finally { await browser.close(); }
});
