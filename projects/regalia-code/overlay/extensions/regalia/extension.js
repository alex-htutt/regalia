'use strict';

const vscode = require('vscode');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { execFile } = require('node:child_process');
const { promisify } = require('node:util');
const { DashboardClient, dashboardUrl } = require('./api');
const model = require('./model');
const { readMarker, writeMarker, projectPath } = require('./project');
const { discover, probe, localAddress, sameDashboard, selectDashboard } = require('./discovery');
const { parseChecks, resolveStage, confine, hashText, commandFor } = require('./checks');
const runner = require('./runner');
const { planSetup, applySetup, markExisting, policySection } = require('./setup');
const { parseRegaliaUri } = require('./uri');
const { describeQuest } = require('./bridge.cjs');
const executeFile = promisify(execFile);

/** A terminal tab that shows streamed command output (check runs, setup installs). */
function outputTerminal(name) {
	const emitter = new vscode.EventEmitter();
	const closed = new vscode.EventEmitter();
	let ready;
	const opened = new Promise(resolve => { ready = resolve; });
	const terminal = vscode.window.createTerminal({ name, pty: { onDidWrite: emitter.event, onDidClose: closed.event, open: () => ready(), close: () => {} } });
	terminal.show(true);
	return {
		terminal, opened,
		write: text => emitter.fire(String(text).replace(/\r?\n/g, '\r\n')),
		dispose: () => { emitter.dispose(); closed.dispose(); }
	};
}

class ProgressTree {
	constructor(controller, kind) {
		this.controller = controller;
		this.kind = kind;
		this.changed = new vscode.EventEmitter();
		this.onDidChangeTreeData = this.changed.event;
	}

	dispose() { this.changed.dispose(); }
	refresh() { this.changed.fire(); }
	getParent() { return undefined; }

	getTreeItem(node) {
		const state = node.expandable ? (node.current ? vscode.TreeItemCollapsibleState.Expanded : vscode.TreeItemCollapsibleState.Collapsed) : vscode.TreeItemCollapsibleState.None;
		const item = new vscode.TreeItem(node.label, state);
		item.id = node.id;
		item.description = node.description;
		item.tooltip = node.tooltip;
		item.contextValue = node.kind;
		if (node.icon) { item.iconPath = new vscode.ThemeIcon(node.icon); }
		if (node.kind === 'checkpoint') {
			item.checkboxState = node.done ? vscode.TreeItemCheckboxState.Checked : vscode.TreeItemCheckboxState.Unchecked;
		}
		if (node.kind === 'clearedCheckpoint') { item.iconPath = new vscode.ThemeIcon(node.done ? 'check' : 'dash'); }
		if (node.kind === 'connection') { item.command = { command: 'regalia.connect', title: 'Connect Dashboard' }; }
		return item;
	}

	async getChildren(node) {
		try {
			await this.controller.load();
			if (!node) {
				return this.kind === 'quests' ? model.questNodes(this.controller.quests) : model.arcNodes(this.controller.arcs);
			}
			if (node.kind === 'quest') { return model.stageNodes(await this.controller.quest(node.questId)); }
			if (node.kind === 'stage' || node.kind === 'clearedStage') {
				return model.checkpointNodes(await this.controller.quest(node.questId), node.stage);
			}
			if (node.kind === 'arc') { return model.conceptNodes(await this.controller.arc(node.arcId)); }
			return [];
		} catch (error) {
			return [{ kind: 'connection', id: `${this.kind}/connection`, label: 'Connect to Regalia', tooltip: error.message, icon: 'plug' }];
		}
	}
}

class Controller {
	constructor(context) {
		this.context = context;
		this.client = new DashboardClient(vscode.workspace.getConfiguration('regalia').get('dashboardUrl'));
		const saved = context.globalState.get('dashboardConnection');
		this.identity = saved?.url === this.client.url ? saved : undefined;
		this.identities = { ...context.globalState.get('dashboardIdentities', {}) };
		this.quests = [];
		this.arcs = [];
		this.questCache = new Map();
		this.arcCache = new Map();
		this.revision = undefined;
		this.loaded = false;
		this.loading = null;
		this.current = null;
		this.disposed = false;
		this.status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 40);
		this.status.command = 'regalia.showCurrent';
		context.subscriptions.push(this.status);
		this.questTree = new ProgressTree(this, 'quests');
		this.arcTree = new ProgressTree(this, 'arcs');
		context.subscriptions.push(this.questTree, this.arcTree);
		this.questView = vscode.window.createTreeView('regalia.quests', { treeDataProvider: this.questTree, manageCheckboxStateManually: true });
		this.arcView = vscode.window.createTreeView('regalia.arcs', { treeDataProvider: this.arcTree });
		context.subscriptions.push(this.questView, this.arcView);
		context.subscriptions.push(this.questView.onDidChangeCheckboxState(event => this.run(async () => {
			try {
				for (const [node, state] of event.items) {
					await this.client.questAction(node.questId, 'check', {
						stage: node.stage, checkpoint: node.checkpoint, done: state === vscode.TreeItemCheckboxState.Checked
					});
				}
			} finally {
				await this.refresh();
			}
		})));
		context.subscriptions.push(vscode.workspace.onDidChangeConfiguration(event => {
			if (event.affectsConfiguration('regalia.dashboardUrl')) {
				this.run(async () => {
					const client = new DashboardClient(vscode.workspace.getConfiguration('regalia').get('dashboardUrl'));
					if (client.url === this.client.url) { return; }
					this.client = client;
					this.identity = undefined;
					this.connectionChecked = false;
					this.lastDiscovery = 0;
					this.current = null;
					await this.refresh();
					await this.detectProject();
				});
			}
		}));
		context.subscriptions.push(vscode.workspace.onDidChangeWorkspaceFolders(() => this.run(() => this.detectProject())));
		const watcher = vscode.workspace.createFileSystemWatcher('**/.regalia/quest.json');
		context.subscriptions.push(watcher);
		for (const event of [watcher.onDidCreate, watcher.onDidChange, watcher.onDidDelete]) {
			context.subscriptions.push(event(() => this.run(() => this.detectProject())));
		}
		// Claude Code's PostToolUse hook touches .regalia/.nudge after a Regalia MCP
		// call (a ticked checkpoint, a note): refresh now instead of on the next poll.
		const nudge = vscode.workspace.createFileSystemWatcher('**/.regalia/.nudge');
		context.subscriptions.push(nudge);
		for (const event of [nudge.onDidCreate, nudge.onDidChange]) {
			context.subscriptions.push(event(() => this.run(async () => { await this.refresh(); this.chat?.render(); })));
		}
		context.subscriptions.push(vscode.window.onDidChangeWindowState(state => { if (state.focused) { this.poll(); } }));
		const timer = setInterval(() => this.poll(), 8000);
		context.subscriptions.push({ dispose: () => { this.disposed = true; clearInterval(timer); } });
	}

	async run(action) {
		try { return await action(); }
		catch (error) { await vscode.window.showErrorMessage(`Regalia: ${error.message}`); }
	}

	async load() {
		await this.ensureConnection();
		if (this.loaded) { return; }
		if (!this.loading) {
			const client = this.client;
			const pending = (async () => {
				const [quests, arcs] = await Promise.all([client.quests(), client.arcs()]);
				if (client !== this.client || this.disposed) { return; }
				this.quests = quests.quests;
				this.arcs = arcs.arcs;
				this.loaded = true;
			})();
			this.loading = pending;
			try { await pending; }
			catch (error) { this.offline = true; throw error; }
			finally { if (this.loading === pending) { this.loading = null; } }
		} else { await this.loading; }
	}

	async useConnection(info) {
		if (this.disposed) { return; }
		if (this.client.url !== info.url || (this.identity && !sameDashboard(this.identity, info))) {
			this.client = new DashboardClient(info.url);
			this.loaded = false;
			this.questCache.clear();
			this.arcCache.clear();
			this.revision = undefined;
			this.current = null;
		}
		this.identity = info;
		this.connectionChecked = true;
		this.offline = false;
		if (info.dashboard_id) {
			this.identities[info.url] = info.dashboard_id;
			this.identities = Object.fromEntries(Object.entries(this.identities).slice(-30));
			await this.context.globalState.update('dashboardIdentities', this.identities);
		}
		await this.context.globalState.update('dashboardConnection', {
			url: info.url, dashboard_id: info.dashboard_id, vault_root: info.vault_root
		});
		await vscode.workspace.getConfiguration('regalia').update('dashboardUrl', info.url, vscode.ConfigurationTarget.Global);
		this.questView.description = info.url.replace(/^https?:\/\//, '');
		this.arcView.description = this.questView.description;
	}

	async ensureConnection({ verify = false } = {}) {
		if (this.connecting) { return this.connecting; }
		if (this.connectionChecked && ((!this.offline && !verify) || Date.now() - this.lastDiscovery < 15000)) {
			if (this.offline) { throw new Error('Dashboard offline. Use Connect Dashboard to choose a running instance.'); }
			return;
		}
		const client = this.client;
		const previous = this.identity;
		this.lastDiscovery = Date.now();
		const pending = (async () => {
			const live = await probe(client.url);
			if (client !== this.client || this.disposed) { return; }
			if (live && (!previous || sameDashboard(live, previous))) { await this.useConnection(live); return; }
			// A manually configured remote server never switches to a local vault.
			const found = localAddress(client.url) ? await discover({ configured: client.url }) : [];
			if (client !== this.client || this.disposed) { return; }
			this.discoveryCount = found.length;
			const chosen = selectDashboard(found, client.url, previous);
			if (chosen) { await this.useConnection(chosen); }
			else {
				this.connectionChecked = true;
				this.offline = true;
				throw new Error(found.length > 1 ? 'Multiple dashboards found. Use Connect Dashboard to choose one.' : 'Dashboard unavailable. Open Regalia, then use Connect Dashboard.');
			}
		})();
		this.connecting = pending;
		try { await pending; }
		finally { if (this.connecting === pending) { this.connecting = null; } }
	}

	async quest(id) {
		if (!this.questCache.has(id)) { this.questCache.set(id, this.client.quest(id)); }
		try { return await this.questCache.get(id); }
		catch (error) { this.questCache.delete(id); throw error; }
	}

	async arc(id) {
		if (!this.arcCache.has(id)) { this.arcCache.set(id, this.client.arc(id)); }
		try { return await this.arcCache.get(id); }
		catch (error) { this.arcCache.delete(id); throw error; }
	}

	async refresh() {
		// Wait for an older inventory before invalidating it so its reply cannot
		// mark a post-action refresh loaded with pre-action data.
		if (this.loading) { await this.loading.catch(() => {}); }
		this.loaded = false;
		this.questCache.clear();
		this.arcCache.clear();
		try {
			await this.load();
			this.questView.message = undefined;
			this.arcView.message = undefined;
			await this.updateStatus();
		} finally {
			this.questTree.refresh();
			this.arcTree.refresh();
			this.home?.refresh().catch(error => this.home.error(error));
		}
	}

	async poll() {
		if (this.polling || this.disposed || !vscode.window.state.focused || (!this.current && !this.questView.visible && !this.arcView.visible && !this.home?.visible)) { return; }
		this.polling = true;
		const wasOffline = this.offline;
		try {
			await this.ensureConnection({ verify: true });
			const client = this.client;
			const revision = await client.revision();
			if (client !== this.client) { return; }
			if (!this.loaded || wasOffline || revision.quests !== this.revision) {
				await this.refresh();
				this.revision = revision.quests;
				await this.detectProject();
			}
			this.offline = false;
			await this.dispatches?.poll();
		} catch (error) {
			this.offline = true;
			this.questView.message = this.discoveryCount > 1 ? 'Multiple dashboards found · Connect Dashboard to choose' : 'Dashboard offline · Connect Dashboard to retry';
			this.arcView.message = this.questView.message;
			if (this.current) { this.status.text = '$(plug) Regalia offline'; this.status.tooltip = error.message; }
			this.home?.refresh().catch(error => this.home.error(error));
		} finally { this.polling = false; }
	}

	async updateStatus() {
		if (!this.current) { this.status.hide(); return; }
		const quest = await this.quest(this.current.questId);
		const progress = model.currentProgress(quest);
		this.status.text = `$(checklist) ${progress.text.replace(/\$\(/g, '(').slice(0, 90)}`;
		this.status.tooltip = progress.tooltip;
		this.status.command = 'regalia.showCurrent';
		this.status.show();
	}

	async detectProject() {
		await this.ensureConnection();
		const client = this.client;
		const previous = this.current;
		this.current = null;
		for (const folder of vscode.workspace.workspaceFolders || []) {
			if (folder.uri.scheme !== 'file') { continue; }
			const marker = await readMarker(folder.uri.fsPath);
			if (!marker) { continue; }
			if (!this.markerMatches(marker)) {
				this.status.text = '$(plug) Quest uses another dashboard';
				this.status.tooltip = `Connect Dashboard to ${marker.dashboardUrl} to resume this project.`;
				this.status.command = 'regalia.connect';
				this.status.show();
				return;
			}
			if (client !== this.client) { return; }
			this.current = marker;
			this.status.command = 'regalia.showCurrent';
			const quest = await this.quest(marker.questId);
			if (quest.status === 'active' && previous?.questId !== marker.questId) {
				await client.questAction(marker.questId, 'resume');
				this.questCache.delete(marker.questId);
			}
			await this.updateStatus();
			return;
		}
		this.status.hide();
	}

	markerMatches(marker) {
		if (marker.dashboardId) { return marker.dashboardId === this.identity?.dashboard_id; }
		return marker.dashboardUrl === this.client.url || Boolean(this.identity?.dashboard_id && this.identities[marker.dashboardUrl] === this.identity.dashboard_id);
	}

	async pickQuest(node) {
		if (node?.questId) { return this.quest(node.questId); }
		await this.load();
		const choice = await vscode.window.showQuickPick(this.quests.filter(quest => quest.status !== 'archived').map(quest => ({ label: quest.title, description: quest.status, id: quest.id })), { title: 'Choose a Quest' });
		return choice ? this.quest(choice.id) : undefined;
	}

	async pickArc(node) {
		if (node?.arcId) { return this.arc(node.arcId); }
		await this.load();
		const choice = await vscode.window.showQuickPick(this.arcs.filter(arc => arc.status !== 'archived').map(arc => ({ label: arc.title, description: arc.phase, id: arc.id })), { title: 'Choose an Arc' });
		return choice ? this.arc(choice.id) : undefined;
	}

	async openQuest(node) {
		await this.load();
		const quest = await this.pickQuest(node);
		if (!quest) { return; }
		const item = model.questNodes(this.quests).find(item => item.id === quest.id);
		if (!item) { throw new Error('This quest is no longer available. Refresh Home.'); }
		await vscode.commands.executeCommand('regalia.quests.focus');
		await this.questView.reveal(item, { select: true, focus: true, expand: 2 });
	}

	async openArc(node) {
		await this.load();
		const arc = await this.pickArc(node);
		if (!arc) { return; }
		const item = model.arcNodes(this.arcs).find(item => item.id === arc.id);
		if (!item) { throw new Error('This arc is no longer available. Refresh Home.'); }
		await vscode.commands.executeCommand('regalia.arcs.focus');
		await this.arcView.reveal(item, { select: true, focus: true, expand: 1 });
	}

	async connect() {
		const found = await vscode.window.withProgress({ location: vscode.ProgressLocation.Window, title: 'Finding Regalia dashboards' },
			() => discover({ configured: this.client.url }));
		if (found.length) {
			const choice = await vscode.window.showQuickPick([
				...found.map(info => ({ label: info.vault_root, description: info.url, info })),
				{ label: 'Enter a Dashboard Address…' }
			], { title: 'Connect to a Running Dashboard', matchOnDescription: true });
			if (!choice) { return; }
			if (choice.info) {
				await this.useConnection(choice.info);
				await this.refresh();
				await this.detectProject();
				return;
			}
		}
		const value = await vscode.window.showInputBox({ title: 'Connect to Regalia', prompt: 'Dashboard address, including its port', value: this.client.url, ignoreFocusOut: true,
			validateInput: value => { try { dashboardUrl(value); } catch (error) { return error.message; } } });
		if (value === undefined) { return; }
		const client = new DashboardClient(value);
		await client.quests();
		const info = await probe(client.url);
		if (!info) { throw new Error('That address did not identify a Regalia dashboard.'); }
		await this.useConnection(info);
		await this.refresh();
		await this.detectProject();
	}

	async create(kind) {
		const text = await vscode.window.showInputBox({ title: kind === 'quest' ? 'New Quest' : 'New Learning Arc', prompt: kind === 'quest' ? 'What do you want to build or finish?' : 'What do you want to understand?', ignoreFocusOut: true, validateInput: value => value.trim().length < 3 ? 'Describe the goal in a few words.' : undefined });
		if (text === undefined) { return; }
		const settings = await this.client.settings();
		const tier = settings.settings.default_tier;
		if (kind === 'quest') {
			const created = await this.client.createQuest({ assignment: text, tier });
			await this.refresh();
			const quest = await this.waitForPlan(created);
			if (!quest) { return; }
			const open = await vscode.window.showInformationMessage(`Quest ready: ${quest.title}`, { detail: `${quest.stages.length} stage(s)${quest.setup?.stack ? ` · ${quest.setup.stack} project` : ''}` }, 'Open Project');
			if (open === 'Open Project') { await this.openProject({ questId: quest.id }); }
			return;
		}
		await this.client.createArc({ goal: text, tier });
		await this.refresh();
		await vscode.window.showInformationMessage('Arc probe is being prepared. Use Arc Actions when ready.');
	}

	/** Follow a forging quest until its plan lands (or fails); undefined if the wait is abandoned. */
	async waitForPlan(created, { interval = 2000, limit = 240000 } = {}) {
		if (created.status !== 'forging') { return created.status === 'active' ? created : undefined; }
		return vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: 'Forging quest plan…', cancellable: true }, async (_progress, token) => {
			const started = Date.now();
			while (!token.isCancellationRequested && Date.now() - started < limit) {
				await new Promise(resolve => setTimeout(resolve, interval));
				const quest = await this.client.quest(created.id);
				if (quest.status === 'active') { this.questCache.delete(quest.id); await this.refresh(); return quest; }
				if (quest.status === 'error') { throw new Error(quest.error || 'The quest plan failed.'); }
			}
			if (!token.isCancellationRequested) { await vscode.window.showInformationMessage('The quest is still being forged. It will appear in Quests when ready.'); }
			return undefined;
		});
	}

	async stageAction(node, action) {
		const quest = await this.pickQuest(node);
		if (!quest) { return; }
		const stage = node?.stage ?? quest.active_stage ?? 0;
		const current = quest.stages[stage];
		if (!current) { throw new Error('This quest has no stages yet. Wait for its plan.'); }
		const data = { stage };
		if (action === 'start' && current.kind === 'learn' && current.predict && !current.prediction) {
			data.text = await vscode.window.showInputBox({ title: 'Make a Prediction', prompt: current.predict, ignoreFocusOut: true });
			if (data.text === undefined) { return; }
		}
		if (action === 'finish') {
			if (!current.cleared && current.kind === 'learn' && (current.recall || []).some(item => !item.attempted_at)) {
				throw new Error('Do the closed-notes recall check before finishing this stage.');
			}
			// Checks run first when the quest's project defines them; their log
			// becomes the stage's evidence. Failing checks can still finish, unverified.
			const run = await this.runStageChecks(quest, stage);
			if (run === null) { return; }
			let proofValue = '';
			if (run) {
				if (!run.passed) {
					const choice = await vscode.window.showWarningMessage('Checks failed', { modal: true, detail: `${run.summary}\n\nFinishing now records this stage as unverified.` }, 'Finish as Unverified', 'Ask Quest Chat');
					if (choice === 'Ask Quest Chat') {
						const failing = run.results.filter(r => !r.passed).map(r => `$ ${r.cmd}\n${r.output.slice(-1500)}`).join('\n\n');
						this.chat.mode = 'quest';
						this.chat.questId = quest.id;
						await this.chat.prefill(`My checks fail and I don't see why yet. What should I look at first?\n\n\`\`\`\n${failing}\n\`\`\``, { selection: false, problems: true });
						return;
					}
					if (choice !== 'Finish as Unverified') { return; }
				}
				proofValue = run.summary;
			}
			data.proof = await vscode.window.showInputBox({ title: 'Verify and Finish', prompt: current.done_when || 'How did you verify the result?', value: proofValue, placeHolder: 'Test result, artifact, or observed behavior', ignoreFocusOut: true,
				validateInput: value => value.trim().length < 3 || value.trim().length > 240 ? 'Use 3–240 characters of evidence.' : undefined });
			if (data.proof === undefined) { return; }
			if (run) {
				const upload = await this.client.uploadQuestFile(quest.id, `checks-stage${stage + 1}-${Date.now()}.log`, runner.logText(run.results, run.git));
				data.evidence = runner.evidence(run.results, run.git, upload.resources?.[0]?.id);
			}
		}
		await this.client.questAction(quest.id, action, data);
		if (action === 'start') {
			await this.client.questAction(quest.id, 'activate', { stage });
			await this.openStageFiles(quest, stage);
		}
		await this.refresh();
	}

	/** The open workspace folder linked to this quest, if any. */
	async questFolder(questId) {
		for (const folder of vscode.workspace.workspaceFolders || []) {
			if (folder.uri.scheme !== 'file') { continue; }
			try { if ((await readMarker(folder.uri.fsPath))?.questId === questId) { return folder.uri.fsPath; } } catch { /* unreadable marker */ }
		}
		return null;
	}

	async stageChecks(quest, stage) {
		const folder = await this.questFolder(quest.id);
		if (!folder) { return null; }
		let text;
		try { text = await fs.readFile(path.join(folder, '.regalia', 'checks.json'), 'utf8'); } catch { return null; }
		const config = parseChecks(text);
		return { folder, text, config, ...resolveStage(config, stage, quest.stages[stage]?.title) };
	}

	async openStageFiles(quest, stage) {
		const found = await this.stageChecks(quest, stage).catch(() => null);
		if (!found) { return; }
		for (const file of found.open) {
			const target = confine(found.folder, file);
			try { await fs.access(target); } catch { continue; }
			await vscode.window.showTextDocument(vscode.Uri.file(target), { preview: false, preserveFocus: true });
		}
	}

	/** Ask once per checks.json content before running its commands. */
	async approveChecks(folder, text, checks) {
		const key = `checksApproved:${folder.toLowerCase()}`;
		if (this.context.globalState.get(key) === hashText(text)) { return true; }
		const list = checks.map(c => `• ${c.name}: ${commandFor(c.cmd)}`).join('\n');
		const ok = await vscode.window.showWarningMessage('Run this project\'s checks?', { modal: true, detail: `.regalia/checks.json runs these commands in ${folder}:\n\n${list}\n\nYou will be asked again if the file changes.` }, 'Run Checks');
		if (ok !== 'Run Checks') { return false; }
		await this.context.globalState.update(key, hashText(text));
		return true;
	}

	/**
	 * Run the stage's checks in a terminal tab. Returns undefined when the
	 * project has no checks (manual proof), null when the user declined, else
	 * { results, git, passed, summary }.
	 */
	async runStageChecks(quest, stage) {
		const found = await this.stageChecks(quest, stage);
		if (!found || !found.checks.length) { return undefined; }
		if (found.stale) {
			const go = await vscode.window.showWarningMessage('This stage changed since checks.json was written, so the project defaults will run.', 'Run Defaults', 'Cancel');
			if (go !== 'Run Defaults') { return null; }
		}
		if (!await this.approveChecks(found.folder, found.text, found.checks)) { return null; }
		await vscode.workspace.saveAll(false);
		const out = outputTerminal(`Regalia checks · stage ${stage + 1}`);
		await Promise.race([out.opened, new Promise(resolve => setTimeout(resolve, 1500))]);
		const results = await vscode.window.withProgress({ location: vscode.ProgressLocation.Window, title: 'Running Regalia checks' },
			() => runner.runChecks(found.checks, found.folder, { onData: out.write }));
		const git = await runner.gitState(found.folder);
		const passed = results.every(r => r.passed);
		const summary = runner.summarize(results, git);
		out.write(`\n${passed ? 'All checks passed.' : 'Some checks failed.'} ${summary}\n`);
		this.lastRun = { questId: quest.id, stage, passed, summary };
		this.updateCheckStatus();
		return { results, git, passed, summary };
	}

	async runChecksCommand(node) {
		const quest = await this.pickQuest(node);
		if (!quest) { return; }
		const stage = node?.stage ?? quest.active_stage ?? 0;
		const run = await this.runStageChecks(quest, stage);
		if (run === undefined) { throw new Error('This project has no checks for that stage. Add them to .regalia/checks.json, or run Set Up Project.'); }
	}

	updateCheckStatus() {
		if (!this.checkStatus) {
			this.checkStatus = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 39);
			this.checkStatus.command = 'regalia.runChecks';
			this.context.subscriptions.push(this.checkStatus);
		}
		if (!this.lastRun || this.lastRun.questId !== this.current?.questId) { this.checkStatus.hide(); return; }
		this.checkStatus.text = this.lastRun.passed ? '$(pass) checks' : '$(error) checks';
		this.checkStatus.tooltip = `${this.lastRun.summary}\nClick to run again.`;
		this.checkStatus.show();
	}

	async recall(node) {
		const quest = await this.pickQuest(node);
		if (!quest) { return; }
		const stage = node?.stage ?? quest.active_stage ?? 0;
		const items = quest.stages[stage]?.recall || [];
		if (!items.length) { throw new Error('This stage has no recall questions.'); }
		const choice = await vscode.window.showQuickPick(items.map(item => ({ label: item.q, description: item.grade || (item.attempted_at ? 'attempted' : 'closed notes'), item })), { title: 'Recall Check' });
		if (!choice) { return; }
		let answer = choice.item.a;
		if (!choice.item.attempted_at) {
			const text = await vscode.window.showInputBox({ title: 'Closed-Notes Recall', prompt: choice.item.q, ignoreFocusOut: true, validateInput: value => !value.trim() ? 'Write an attempt before viewing the answer.' : undefined });
			if (text === undefined) { return; }
			const result = await this.client.questAction(quest.id, 'recall_attempt', { stage, recall: choice.item.id, text });
			answer = result.recall.a;
			await this.refresh();
		}
		const grade = await this.grade(answer);
		if (grade) { await this.client.questAction(quest.id, 'recall_grade', { stage, recall: choice.item.id, grade }); await this.refresh(); }
	}

	async grade(answer) {
		const choice = await vscode.window.showInformationMessage('Compare Your Answer', {
			modal: true, detail: answer || 'No reference answer was provided.'
		}, 'Got it', 'Partly', 'Missed it');
		return { 'Got it': 'got', 'Partly': 'partly', 'Missed it': 'missed' }[choice];
	}

	async arcActions(node) {
		const arc = await this.pickArc(node);
		if (!arc) { return; }
		if (arc.job && !arc.job.error) { throw new Error(`Regalia is preparing this arc (${arc.job.kind}).`); }
		const actions = arc.phase === 'probe' ? [
			{ label: 'Answer a Probe Question', id: 'answer' }, { label: 'Build Concept Plan', id: 'plan' }
		] : arc.phase === 'plan' ? [{ label: 'Accept Concept Plan', id: 'accept' }] : [
			{ label: 'Open Current Quest Project', id: 'open' }, { label: 'Forge Next Quest', id: 'next' },
			...(arc.detail_needed ? [{ label: 'Plan Next Section', id: 'section' }] : [])
		];
		const action = await vscode.window.showQuickPick(actions, { title: arc.title });
		if (!action) { return; }
		if (action.id === 'open') {
			if (!arc.current_quest) { throw new Error('Forge the next quest first.'); }
			return this.openProject({ questId: arc.current_quest });
		}
		if (action.id === 'answer') { return this.answerProbe(arc); }
		const data = action.id === 'section' ? { section: arc.detail_needed } : {};
		await this.client.arcAction(arc.id, action.id === 'section' ? 'plan' : action.id, data);
		await this.refresh();
	}

	async answerProbe(arc) {
		const choices = (arc.probe || []).filter(probe => !probe.answered_at || (probe.kind === 'recall' && !probe.grade)).map(probe => ({ label: probe.q, probe }));
		if (!choices.length) { throw new Error('Probe answers are complete. Build the concept plan.'); }
		const choice = await vscode.window.showQuickPick(choices, { title: 'Arc Probe' });
		if (!choice) { return; }
		const probe = choice.probe;
		let result;
		if (probe.answered_at) { result = { probe }; }
		else {
			const data = { probe: probe.id };
			if (probe.kind === 'choice') {
				const option = await vscode.window.showQuickPick([...probe.options.map((label, index) => ({ label, index })), { label: "I don't know", index: -1 }], { title: probe.q });
				if (!option) { return; }
				Object.assign(data, option.index < 0 ? { dont_know: true } : { choice: option.index });
			} else {
				data.text = await vscode.window.showInputBox({ title: 'Arc Probe', prompt: probe.q, placeHolder: 'Leave blank to record “I don’t know”', ignoreFocusOut: true });
				if (data.text === undefined) { return; }
				if (!data.text.trim()) { data.dont_know = true; }
			}
			result = await this.client.arcAction(arc.id, 'answer', data);
			await this.refresh();
		}
		if (probe.kind === 'recall' && !result.probe.dont_know) {
			const grade = await this.grade(String(result.probe.answer || ''));
			if (grade) { await this.client.arcAction(arc.id, 'grade', { probe: probe.id, grade }); await this.refresh(); }
		} else { await vscode.window.showInformationMessage(result.probe.why || 'Answer recorded.'); }
	}

	async nextQuest(node) {
		const arc = await this.pickArc(node);
		if (!arc) { return; }
		await this.client.arcAction(arc.id, 'next');
		await this.refresh();
	}

	projectKey(quest) { return `project:${this.identity?.dashboard_id || this.client.url}:${quest.id}`; }

	/**
	 * Open Project: every quest opens its own dashboard-managed folder under
	 * quests/<arc>/NN-<quest> (or quests/<course>/<quest>), with no prompts in
	 * between. Folders remembered from the old create/link flow are ignored;
	 * linking an outside folder is the separate Link Existing Folder command.
	 */
	async openProject(node) {
		const quest = await this.pickQuest(node);
		if (!quest) { return; }
		return this.openQuestFolder(quest, this.projectKey(quest));
	}

	/** Link Existing Folder: tie a folder outside quests/ to a quest, then open it. */
	async linkFolder(node) {
		const quest = await this.pickQuest(node);
		if (!quest) { return; }
		const key = this.projectKey(quest);
		const chosen = await vscode.window.showOpenDialog({ canSelectFolders: true, canSelectFiles: false, canSelectMany: false, openLabel: 'Link Quest Project' });
		if (!chosen?.length) { return; }
		if (chosen[0].scheme !== 'file') { throw new Error('Choose a folder on the dashboard’s computer.'); }
		const folder = chosen[0].fsPath;
		const existing = await readMarker(folder);
		if (existing && (existing.questId !== quest.id || !this.markerMatches(existing))) {
			const replace = await vscode.window.showWarningMessage('This folder is linked to another quest. Replace its quest link?', { modal: true }, 'Replace Link');
			if (replace !== 'Replace Link') { return; }
		}
		await writeMarker(folder, { version: 1, questId: quest.id, arcId: quest.arc || undefined, dashboardUrl: this.client.url, dashboardId: this.identity?.dashboard_id });
		await this.context.globalState.update(key, folder);
		// Setup runs before the folder opens: opening it restarts this extension host.
		await this.setupProject(quest, folder);
		await vscode.commands.executeCommand('vscode.openFolder', vscode.Uri.file(folder), { forceNewWindow: false });
		await this.detectProject();
	}

	/**
	 * The dashboard-managed folder: create or restore it (idempotent), make sure
	 * it is linked to this quest, add the agent files on first open without a
	 * preview, then open it.
	 */
	async openQuestFolder(quest, key) {
		const project = await this.client.questProject(quest.id);
		const vaultRoot = project.vault_root || (await this.client.settings()).vault_root;
		const folder = projectPath(vaultRoot, project.path);
		let existing = null;
		try { existing = await readMarker(folder); } catch { /* unreadable marker: rewritten below */ }
		if (existing && existing.questId !== quest.id) {
			const replace = await vscode.window.showWarningMessage(`${project.path} is linked to another quest. Link it to “${quest.title}” instead?`, { modal: true }, 'Replace Link');
			if (replace !== 'Replace Link') { return; }
		}
		if (!existing || existing.questId !== quest.id || !this.markerMatches(existing)) {
			await writeMarker(folder, { version: 1, questId: quest.id, arcId: quest.arc || undefined, dashboardUrl: this.client.url, dashboardId: this.identity?.dashboard_id });
		}
		await this.context.globalState.update(key, folder);
		let ready = false;
		try { await fs.access(path.join(folder, '.regalia', 'bridge.cjs')); ready = true; } catch { /* first open */ }
		// Setup runs before the folder opens: opening it restarts this extension host.
		if (!ready) { await this.setupProject(quest, folder, { quick: true }); }
		await vscode.commands.executeCommand('vscode.openFolder', vscode.Uri.file(folder), { forceNewWindow: false });
		await this.detectProject();
	}

	async coursePolicy(course) {
		if (!course) { return ''; }
		const slug = String(course).toLowerCase().replace(/[^a-z0-9_-]/g, '');
		const settings = await this.client.settings();
		for (const area of ['schoolwork', 'courses']) {
			try { return policySection(await fs.readFile(path.join(settings.vault_root, area, slug, `_context_${slug}.md`), 'utf8')); }
			catch { /* not in this area */ }
		}
		return '';
	}

	async pickStack(preselect) {
		const { stacks } = await this.client.stacks();
		if (preselect && stacks.some(s => s.id === preselect)) { return this.client.stack(preselect); }
		const choice = await vscode.window.showQuickPick([
			...stacks.map(s => ({ label: s.name, description: s.id, detail: s.description, id: s.id })),
			{ label: 'No template', description: 'agent files only', id: '' }
		], { title: 'Project Template', placeHolder: 'The toolchain this project uses' });
		if (!choice) { return undefined; }
		return choice.id ? this.client.stack(choice.id) : null;
	}

	/**
	 * Set Up Project: preview every file and command, write only what is kept,
	 * never overwrite. Returns false when the user skipped it.
	 */
	async setupProject(quest, folder, { stack: chosenStack, quick = false } = {}) {
		let stack = chosenStack;
		if (stack === undefined && quick) {
			// Quick: the dashboard already chose the stack and copied its files.
			stack = quest?.setup?.stack ? await this.client.stack(quest.setup.stack).catch(() => null) : null;
		} else if (stack === undefined) {
			stack = await this.pickStack(quest?.setup?.stack);
			if (stack === undefined) { return false; }
		}
		const bridge = await fs.readFile(path.join(this.context.extensionPath, 'bridge.cjs'), 'utf8');
		const plan = planSetup({ quest, stack, policy: await this.coursePolicy(quest?.course), bridge });
		const files = await markExisting(folder, plan.files);
		let inGit = false;
		try { await executeFile('git', ['rev-parse', '--is-inside-work-tree'], { cwd: folder, windowsHide: true }); inGit = true; } catch { /* not a repository */ }
		const fileItems = files.filter(f => !f.exists).map(f => ({ label: f.path, description: f.kind, picked: true, file: f }));
		const commandItems = [
			...plan.install.map(step => ({ label: `$(terminal) ${step.name}`, description: step.cmd, picked: true, command: step.cmd })),
			...(inGit ? [] : [{ label: '$(git-commit) git init + first commit', description: 'git init && git add -A && git commit', picked: true, git: true }])
		];
		const kept = files.filter(f => f.exists).map(f => f.path);
		let result;
		let chosen;
		if (quick) {
			// Files are additive and never overwrite, so they go in unasked;
			// commands still need a yes because they run on this machine.
			result = await applySetup(folder, files, fileItems.map(i => i.file.path));
			chosen = commandItems.length ? await vscode.window.showQuickPick(commandItems, {
				canPickMany: true, ignoreFocusOut: true, title: `Finish Setup · ${quest?.title || path.basename(folder)}`,
				placeHolder: 'Project files are in place. Run these now? Untick any; Esc skips them'
			}) : [];
			chosen = chosen || [];
		} else {
			const items = [...fileItems, ...commandItems];
			if (!items.length) { return true; }
			chosen = await vscode.window.showQuickPick(items, {
				canPickMany: true, ignoreFocusOut: true, title: `Set Up Project · ${quest?.title || path.basename(folder)}`,
				placeHolder: kept.length ? `Existing files are kept: ${kept.join(', ').slice(0, 120)}` : 'Untick anything you do not want; Esc skips setup'
			});
			if (!chosen) { return false; }
			result = await applySetup(folder, files, chosen.filter(i => i.file).map(i => i.file.path));
		}
		const commands = chosen.filter(i => i.command).map(i => i.command);
		const git = chosen.some(i => i.git);
		if (commands.length || git) {
			const out = outputTerminal('Regalia setup');
			await Promise.race([out.opened, new Promise(resolve => setTimeout(resolve, 1500))]);
			for (const cmd of commands) {
				out.write(`\n$ ${cmd}\n`);
				const run = await runner.runCommand({ cmd, cwd: folder, timeout: 600, onData: out.write });
				if (run.exit !== 0) { out.write(`\n[exit ${run.exit}${run.timedOut ? ', timed out' : ''}: later steps still run]\n`); }
			}
			if (git) {
				for (const cmd of ['git init -q', 'git add -A', 'git commit -qm "chore: set up project from Regalia"']) {
					out.write(`\n$ ${cmd}\n`);
					const run = await runner.runCommand({ cmd, cwd: folder, timeout: 60, onData: out.write });
					if (run.exit !== 0) { out.write('\n[git step failed: commit manually after setting user.name/user.email]\n'); break; }
				}
			}
		}
		const done = vscode.window.showInformationMessage(`Set up ${result.written.length} file(s)${result.skipped.length ? `, kept ${result.skipped.length} existing` : ''}.`);
		if (!quick) { await done; }
		return true;
	}

	async setupCommand() {
		const folder = vscode.workspace.workspaceFolders?.[0];
		if (!folder || folder.uri.scheme !== 'file') { throw new Error('Open a project folder first.'); }
		const marker = await readMarker(folder.uri.fsPath);
		const quest = marker && this.markerMatches(marker) ? await this.quest(marker.questId) : null;
		await this.setupProject(quest, folder.uri.fsPath);
	}

	/** A vault project with the same AI-native setup, without a quest. */
	async newProject() {
		const name = await vscode.window.showInputBox({ title: 'New Project', prompt: 'Project name', ignoreFocusOut: true, validateInput: value => !value.trim() ? 'Enter a project name.' : undefined });
		if (name === undefined) { return; }
		const area = await vscode.window.showInputBox({ title: 'Vault Area', value: 'projects', ignoreFocusOut: true, validateInput: value => !/^[A-Za-z0-9][A-Za-z0-9 _-]{0,63}$/.test(value) ? 'Use a single top-level folder name.' : undefined });
		if (area === undefined) { return; }
		const stack = await this.pickStack();
		if (stack === undefined) { return; }
		const settings = await this.client.settings();
		const project = await this.client.createProject({ name, area, topic: name });
		const folder = projectPath(settings.vault_root, project.path);
		await this.setupProject(null, folder, { stack });
		await vscode.commands.executeCommand('vscode.openFolder', vscode.Uri.file(folder), { forceNewWindow: false });
	}

	/** The Claude (Regalia) terminal: claude in the project, with quest context when no hook supplies it. */
	async claudeProfile() {
		const folder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || os.homedir();
		const quote = value => process.platform === 'win32' ? `'${value.replace(/'/g, "''")}'` : `'${value.replace(/'/g, `'\\''`)}'`;
		let command = 'claude';
		let hooked = false;
		try { hooked = JSON.parse(await fs.readFile(path.join(folder, '.claude', 'settings.json'), 'utf8'))?.hooks?.SessionStart?.length > 0; } catch { /* no project settings */ }
		if (!hooked && this.current) {
			try {
				const quest = await this.quest(this.current.questId);
				// The Windows claude.CMD shim truncates multi-line arguments, so
				// the context travels in a file.
				const file = path.join(os.tmpdir(), `regalia-claude-${this.current.questId}.md`);
				await fs.writeFile(file, `${describeQuest(quest)}\n`);
				command = `claude --append-system-prompt-file ${quote(file)}`;
			} catch { /* dashboard offline: plain claude */ }
		}
		const options = process.platform === 'win32'
			? { name: 'Claude (Regalia)', shellPath: 'powershell.exe', shellArgs: ['-NoLogo', '-NoExit', '-Command', command], cwd: folder }
			: { name: 'Claude (Regalia)', shellPath: process.env.SHELL || '/bin/bash', shellArgs: ['-lc', `${command}; exec "${process.env.SHELL || '/bin/bash'}"`], cwd: folder };
		return { ...options, iconPath: new vscode.ThemeIcon('sparkle') };
	}

	async openClaude() {
		const terminal = vscode.window.createTerminal(await this.claudeProfile());
		terminal.show();
	}

	async handleUri(uri) {
		const link = parseRegaliaUri(uri);
		if (!link) { throw new Error('That Regalia link is not recognised.'); }
		if (link.action === 'open') { return this.openProject({ questId: link.questId }); }
		this.chat.mode = 'quest';
		this.chat.questId = link.questId;
		await vscode.commands.executeCommand('regalia.chat.focus');
		await this.chat.render();
	}
}

function activate(context) {
	const controller = new Controller(context);
	const { Home } = require('./home');
	const home = controller.home = new Home(context, controller);
	const commands = {
		openHome: () => home.show(), pinProject: () => home.pinCurrent(),
		openQuest: node => controller.openQuest(node), openArc: node => controller.openArc(node),
		refresh: () => controller.refresh(), connect: () => controller.connect(),
		newQuest: () => controller.create('quest'), newArc: () => controller.create('arc'),
		openProject: node => controller.openProject(node), linkFolder: node => controller.linkFolder(node),
		startStage: node => controller.stageAction(node, 'start'), finishStage: node => controller.stageAction(node, 'finish'),
		recall: node => controller.recall(node), arcActions: node => controller.arcActions(node), nextQuest: node => controller.nextQuest(node),
		openDashboard: () => vscode.env.openExternal(vscode.Uri.parse(controller.client.url)),
		showCurrent: async () => {
			await vscode.commands.executeCommand('workbench.view.extension.regalia');
			if (!controller.current) { return; }
			await controller.load();
			const node = model.questNodes(controller.quests).find(node => node.id === controller.current.questId);
			if (node) { await controller.questView.reveal(node, { select: true, focus: true, expand: 2 }); }
		}
	};
	// Integration milestones: chat panel, checks, setup, dispatches, links, Claude terminal.
	// Loaded here (like Home) so the Controller stays testable without an editor host.
	const { ChatPanel } = require('./chat');
	const { DispatchTree, SCHEME } = require('./dispatches');
	const chat = controller.chat = new ChatPanel(controller, context);
	// Python extensions from Open VSX lack pet (their environment locator): put
	// it in place at startup and whenever extensions change (installs, updates).
	const { ensurePet } = require('./pet');
	const placePet = async () => {
		const result = await ensurePet(vscode.extensions.all.map(e => ({ id: e.id, extensionPath: e.extensionPath })));
		controller.petResult = result;
		if (result.installed.length) {
			const choice = await vscode.window.showInformationMessage(`Regalia Code added the Python environment locator (pet) to ${result.installed.map(i => i.id).join(', ')}. Reload to finish.`, 'Reload Window');
			if (choice === 'Reload Window') { await vscode.commands.executeCommand('workbench.action.reloadWindow'); }
		}
		return result;
	};
	controller.placePet = placePet;
	placePet().catch(error => console.warn('Regalia: could not place pet', error));
	context.subscriptions.push(vscode.extensions.onDidChange(() => placePet().catch(() => {})));
	context.subscriptions.push(vscode.window.registerWebviewViewProvider('regalia.chat', chat, { webviewOptions: { retainContextWhenHidden: true } }));
	const dispatches = controller.dispatches = new DispatchTree(controller);
	context.subscriptions.push(dispatches, vscode.window.createTreeView('regalia.dispatches', { treeDataProvider: dispatches }));
	context.subscriptions.push(vscode.workspace.registerTextDocumentContentProvider(SCHEME, dispatches));
	context.subscriptions.push(vscode.window.registerUriHandler({ handleUri: uri => controller.run(() => controller.handleUri(uri)) }));
	context.subscriptions.push(vscode.window.registerTerminalProfileProvider('regalia.claude', {
		provideTerminalProfile: async () => new vscode.TerminalProfile(await controller.claudeProfile())
	}));
	const selectionText = () => {
		const editor = vscode.window.activeTextEditor;
		return editor && !editor.selection.isEmpty ? editor.document.getText(editor.selection) : '';
	};
	Object.assign(commands, {
		runChecks: node => controller.runChecksCommand(node),
		setupProject: () => controller.setupCommand(),
		newProject: () => controller.newProject(),
		openClaude: () => controller.openClaude(),
		openChat: () => vscode.commands.executeCommand('regalia.chat.focus'),
		chatCommands: () => chat.commandPicker(),
		askSelection: () => chat.prefill(selectionText() ? 'Explain what this code does and anything that looks wrong:' : 'About the current file:', { selection: true }),
		askError: () => {
			const editor = vscode.window.activeTextEditor;
			const line = editor?.selection.active.line;
			const here = editor ? vscode.languages.getDiagnostics(editor.document.uri).filter(d => d.range.start.line <= line && d.range.end.line >= line) : [];
			const text = here.length ? `Help me understand this error (line ${line + 1}): ${here.map(d => d.message).join(' / ')}` : 'Help me understand the problems in this file.';
			return chat.prefill(text, { problems: true, selection: true });
		},
		refreshDispatches: async () => { await dispatches.refreshList(false); dispatches.changed.fire(); },
		launchDispatch: item => dispatches.launch(item),
		reviewDispatch: item => dispatches.review(item),
		applyDispatch: item => dispatches.apply(item, 'apply'),
		discardDispatch: item => dispatches.apply(item, 'discard')
	});
	for (const [name, action] of Object.entries(commands)) {
		context.subscriptions.push(vscode.commands.registerCommand(`regalia.${name}`, (...args) => controller.run(() => action(...args))));
	}
	home.startup().catch(error => home.error(error));
	// Dashboard downtime during editor startup should leave a usable reconnect
	// action, without a popup on every launch.
	controller.detectProject().catch(error => {
		controller.status.text = '$(plug) Regalia disconnected';
		controller.status.tooltip = error.message;
		controller.status.command = 'regalia.connect';
		controller.status.show();
	});
	// Extension API (exports): used by the editor-host integration test, which
	// answers this extension's prompts through its own `vscode` namespace.
	return { controller, vscode };
}

module.exports = { activate };
