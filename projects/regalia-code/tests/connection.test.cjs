const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createRequire } = require('node:module');
const { dashboardUrl } = require('../overlay/extensions/regalia/api');
const discovery = require('../overlay/extensions/regalia/discovery');

const first = { url: 'http://127.0.0.1:12341', dashboard_id: 'a'.repeat(24), vault_root: 'C:\\Vault-a' };
const second = { url: 'http://127.0.0.1:12342', dashboard_id: 'b'.repeat(24), vault_root: 'C:\\Vault-b' };

function harness({ url = 'http://127.0.0.1:5000', saved, found = [], live = new Map() } = {}) {
	const state = new Map(Object.entries(saved || {}));
	const calls = [];
	let searches = 0;
	let choose = items => items[0];
	const disposable = { dispose() {} };
	const event = () => disposable;
	const view = () => ({ ...disposable, visible: true, onDidChangeCheckboxState: event });
	const vscode = {
		StatusBarAlignment: { Left: 1 }, ConfigurationTarget: { Global: 1 }, ProgressLocation: { Window: 1 },
		EventEmitter: class { event = event; fire() {} dispose() {} },
		workspace: {
			workspaceFolders: [], onDidChangeConfiguration: event, onDidChangeWorkspaceFolders: event,
			createFileSystemWatcher: () => ({ ...disposable, onDidCreate: event, onDidChange: event, onDidDelete: event }),
			getConfiguration: () => ({ get: () => url, update: async (_, value) => { url = value; } })
		},
		window: {
			state: { focused: true }, createTreeView: view, onDidChangeWindowState: event,
			createStatusBarItem: () => ({ ...disposable, hide() {}, show() {} }),
			withProgress: (_, action) => action(), showQuickPick: items => choose(items)
		}
	};
	class Client {
		constructor(value) { this.url = dashboardUrl(value); }
		async quests() { calls.push(['quests', this.url]); return { quests: [] }; }
		async arcs() { calls.push(['arcs', this.url]); return { arcs: [] }; }
		async revision() { calls.push(['revision', this.url]); return { quests: 'revision-1' }; }
	}
	const file = path.resolve(__dirname, '../overlay/extensions/regalia/extension.js');
	const nativeRequire = createRequire(file);
	const module = { exports: {} };
	vm.runInNewContext(`${fs.readFileSync(file, 'utf8')}\nmodule.exports.Controller = Controller;`, {
		module, setInterval: () => 1, clearInterval() {},
		require: name => name === 'vscode' ? vscode : name === './api' ? { DashboardClient: Client, dashboardUrl } : name === './discovery' ? {
			...discovery, probe: async value => live.get(value) || null,
			discover: async () => { searches++; return found; }
		} : nativeRequire(name)
	}, { filename: file });
	const controller = new module.exports.Controller({ subscriptions: [], globalState: {
		get: (key, fallback) => state.has(key) ? state.get(key) : fallback,
		update: async (key, value) => { state.set(key, value); }
	} });
	return { controller, state, calls, live, setChoice: callback => { choose = callback; }, searches: () => searches };
}

test('editor startup discovers a sole dashboard and remembers its identity', async () => {
	const h = harness({ found: [first] });
	await Promise.all([h.controller.load(), h.controller.ensureConnection()]);
	assert.equal(h.searches(), 1, 'Concurrent startup requests share discovery');
	assert.equal(h.controller.client.url, first.url);
	assert.equal(h.state.get('dashboardConnection').dashboard_id, first.dashboard_id);
	assert.equal(h.controller.questView.description, '127.0.0.1:12341');
	assert.deepEqual(h.calls.map(call => call[1]), [first.url, first.url]);
});

test('multiple dashboards require a choice and Connect Dashboard uses the selected instance', async () => {
	const h = harness({ found: [first, second] });
	await assert.rejects(h.controller.load(), /Multiple dashboards/);
	assert.equal(h.calls.length, 0);
	h.setChoice(items => items.find(item => item.info?.dashboard_id === second.dashboard_id));
	await h.controller.connect();
	assert.equal(h.controller.client.url, second.url);
	assert.equal(h.controller.loaded, true);
});

test('focused polling follows the remembered vault after a port change and keeps project links valid', async () => {
	const moved = { ...first, url: 'http://127.0.0.1:12343' };
	const h = harness({ url: first.url, saved: {
		dashboardConnection: first, dashboardIdentities: { [first.url]: first.dashboard_id }
	}, found: [second, moved] });
	h.controller.loaded = true;
	h.controller.connectionChecked = true;
	await h.controller.poll();
	assert.equal(h.controller.client.url, moved.url);
	assert.equal(h.controller.loaded, true);
	assert.ok(h.calls.every(call => call[1] === moved.url));
	assert.equal(h.controller.markerMatches({ dashboardUrl: first.url, dashboardId: first.dashboard_id }), true);
	assert.equal(h.controller.markerMatches({ dashboardUrl: first.url }), true, 'Previously known legacy marker follows the same vault');
	assert.equal(h.controller.markerMatches({ dashboardUrl: moved.url, dashboardId: second.dashboard_id }), false);
});

test('a reused port cannot silently switch a remembered connection to another vault', async () => {
	const impostor = { ...second, url: first.url };
	const h = harness({ url: first.url, saved: { dashboardConnection: first }, found: [impostor], live: new Map([[first.url, impostor]]) });
	await assert.rejects(h.controller.load(), /Dashboard unavailable/);
	assert.equal(h.calls.length, 0, 'No quest data requested from the wrong vault');
});

test('an unavailable manual remote connection does not switch to a local dashboard', async () => {
	const h = harness({ url: 'https://regalia.example.test', found: [first] });
	await assert.rejects(h.controller.load(), /Dashboard unavailable/);
	assert.equal(h.searches(), 0);
	assert.equal(h.controller.client.url, 'https://regalia.example.test');
});

test('recovery at the same address clears offline messages even when the revision is unchanged', async () => {
	const h = harness({ url: first.url, live: new Map([[first.url, first]]) });
	h.controller.loaded = true;
	h.controller.connectionChecked = true;
	h.controller.identity = first;
	h.controller.offline = true;
	h.controller.revision = 'revision-1';
	h.controller.questView.message = 'Dashboard offline';
	await h.controller.poll();
	assert.equal(h.controller.offline, false);
	assert.equal(h.controller.questView.message, undefined);
	assert.ok(h.calls.some(call => call[0] === 'quests'), 'Recovery refreshes data and status');
});
